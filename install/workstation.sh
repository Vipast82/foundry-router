#!/bin/bash
# Foundry main workstation installer (docs/plans/LINUX_WORKSTATION_PLAN.md W3): one run turns a
# Debian 13 / Ubuntu 24.04 machine (a Linux PC, or a Proxmox LXC made by
# create-workstation-lxc.sh) into a Foundry main workstation: the coordinator, the Kilo server
# (and OpenCode's, for a project that uses it), the game checkout, Blender for asset sprints,
# and optionally a Studio for main sprints in the Studio slot container on this same machine.
#
# Before you run it: Foundry router → Access → Machines → "Add a workstation". That gives you a
# one-time ENROLLMENT CODE (FNDR-XXXX-XXXX-XXXX).
#
# As root on the new workstation:
#   apt-get update -qq && apt-get install -y -qq curl
#   curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/install/workstation.sh
#   bash workstation.sh --router http://<router>:11435
#
# The GUI way on a Linux desktop is the Foundry Client AppImage: its first run opens the Setup
# wizard, which does the same with checkboxes. This script is the way for a server, an LXC or a
# headless machine (docs/INSTALL_WORKSTATION.md).
#
# It asks for the router address (unless --router) and the code, then:
#   1. installs git and Python (apt) and creates the `foundry` user;
#   2. trades the code for this workstation's keys, stored in the client's secret store
#      (never shown), and the game's clone settings;
#   3. fetches Foundry at the router's version into <root>/app, clones the game into
#      <root>/game/<id>, writes client.toml, project.toml and kilo.jsonc (opencode.jsonc
#      too when the project's coding client is OpenCode), then installs the tools with
#      `foundry-client provision` from the release's install/components.toml: Node 22,
#      PowerShell 7, Kilo and / or OpenCode (as the project uses them), the Studio MCP server,
#      luau-lsp, rokit and the game's rokit.toml tools, Blender 4.5 LTS; every download is
#      checked against its pinned SHA-256 / npm integrity (machine-wide steps as root, the
#      game's tools as the `foundry` user);
#   4. with --import FILE, brings over the work exported from the old workstation (W4);
#   5. with a Studio here, runs the Studio slot installer for it (20-40 min the first time);
#   6. installs the Foundry Client as a systemd service (starts at boot, no sign-in needed),
#      starts it, applies the Kilo rules and runs `doctor`.
# A new workstation starts on STANDBY when another one already runs the project: it starts no
# sprints until you press Make active on Access → Machines.
#
# Options:
#   --router URL          the router (default: asks; an enrolled machine: its client.toml's)
#   --code-stdin          read the enrollment code from stdin (non-interactive; an empty line
#                         on an enrolled machine = repair)
#   --fingerprint SHA256  the router's HTTPS certificate (an https router)
#   --root DIR            where everything lives (default /srv/foundry)
#   --repair              no code: repair / upgrade with this machine's enrolment
#   --reenrol             ask for a code even on an enrolled machine (fresh keys)
#   --project ID          with --repair: which of this machine's projects (default: its first)
#   --install-anyway      go on below the router's recommended minimum specs (asked otherwise;
#                         a repair or update only warns)
#   --components LIST     the tools: default | all | a,b,c | default,-blender,+rojo
#                         (foundry-client provision --plan lists them)
#   --import FILE         an export from the old workstation (foundry-client workstation export)
#   --import-only FILE    on an installed workstation: stop the client, import, start it again
#                         (no enrollment code needed)
#   --secret-store MODE   file (default: a mode-600 file, D-L5) | auto | keyring
#   --no-studio           skip the Studio here even if the router added one
#   --skip-tools          skip the tools (testing)
#   --tools-only          git, Python and the tools, then stop (image builds; no router); the
#                         provisioner comes from --source DIR, the checkout this script is in,
#                         or /opt/foundry-install/src
#   --no-start            stop before starting the service (testing)
#   --uninstall           remove Foundry from this machine; needs --keep-state|--delete-state
#                         AND --keep-game|--delete-game (nothing is assumed); --yes skips the
#                         typed confirmation
# Re-running is safe: what exists is kept (client.toml edits, the Kilo / OpenCode passwords,
# project.toml, kilo.jsonc). An enrolled machine needs NO code: press Enter at the code
# question to repair / upgrade with its keys. A code from "Add a workstation" with another
# project ADDS that project (its keys stay); New code re-enrolls (fresh keys, the running
# client is restarted so it keeps none of the old ones).
set -euo pipefail

REPO="${FOUNDRY_REPO:-https://github.com/Vipast82/foundry-router.git}"   # a fork or a test copy
ROOT=/srv/foundry ; ROUTER="" ; CODE="" ; FINGERPRINT="" ; CODE_STDIN=0 ; IMPORT=""
STORE=file ; STUDIO=1 ; TOOLS=1 ; START=1 ; IMPORT_ONLY=0 ; MODE=auto ; WANT_PROJECT=""
USER_NAME=foundry
TOOLS_ONLY=0 ; COMPONENTS=default ; SOURCE="" ; UN_STATE="" ; UN_GAME="" ; YES=0 ; INSTALL_ANYWAY=0
# Every tool's pin is in install/components.toml (checked against install/pins.env by
# tests/test_components_manifest.py); this script installs only git and Python itself.
ORIG_ARGS=("$@")
while [ $# -gt 0 ]; do
    case "$1" in
        --router) ROUTER="$2"; shift 2 ;;
        --code-stdin) CODE_STDIN=1; shift ;;
        --fingerprint) FINGERPRINT="$2"; shift 2 ;;
        --root) ROOT="$2"; [ "$ROOT" = / ] || ROOT="${ROOT%/}"; shift 2 ;;
        --repair) MODE=repair; shift ;;
        --reenrol|--reenroll) MODE=enrol; shift ;;
        --project) WANT_PROJECT="$2"; shift 2 ;;
        --import) IMPORT="$2"; shift 2 ;;
        --import-only) IMPORT="$2"; IMPORT_ONLY=1; shift 2 ;;
        --secret-store) STORE="$2"; shift 2 ;;
        --no-studio) STUDIO=0; shift ;;
        --skip-tools) TOOLS=0; shift ;;
        --install-anyway) INSTALL_ANYWAY=1; shift ;;
        --tools-only) TOOLS_ONLY=1; shift ;;   # install the packages and tools, then stop (image builds)
        --components) COMPONENTS="$2"; shift 2 ;;
        --source) SOURCE="${2%/}"; shift 2 ;;
        --no-start) START=0; shift ;;
        --uninstall) MODE=uninstall; shift ;;
        --keep-state|--delete-state) UN_STATE="${1#--}"; shift ;;
        --keep-game|--delete-game) UN_GAME="${1#--}"; shift ;;
        --yes) YES=1; shift ;;
        -h|--help) sed -n '2,69p' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done
case "$STORE" in file|auto|keyring) ;; *) echo "--secret-store: file, auto or keyring" >&2; exit 2 ;; esac
if [ "$MODE" = uninstall ]; then
    if [ -z "$UN_STATE" ] || [ -z "$UN_GAME" ]; then
        echo "--uninstall needs --keep-state or --delete-state AND --keep-game or --delete-game: nothing is assumed" >&2
        exit 2
    fi
elif [ -n "$UN_STATE$UN_GAME" ]; then
    echo "--keep-/--delete-state and --keep-/--delete-game go with --uninstall only" >&2; exit 2
fi

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
TTY=/dev/tty
HAVE_TTY=0; if (exec < "$TTY") 2>/dev/null; then HAVE_TTY=1; fi
ask() {   # ask VAR "question" default
    local var="$1" q="$2" def="$3" ans=""
    if [ "$HAVE_TTY" = 0 ]; then printf -v "$var" '%s' "$def"; return; fi
    read -r -p "$q${def:+ [$def]}: " ans < "$TTY" || true
    printf -v "$var" '%s' "${ans:-$def}"
}
[ "$(id -u)" = 0 ] || die "run this as root (sudo bash workstation.sh)"
[ -z "$IMPORT" ] || [ -f "$IMPORT" ] || die "--import: no file $IMPORT"
[ -z "$IMPORT" ] || IMPORT="$(cd "$(dirname "$IMPORT")" && pwd)/$(basename "$IMPORT")"
FPY="$ROOT/venv/bin/python"
as_user() { runuser -u "$USER_NAME" -- env HOME="$HOME_DIR" "$@"; }
uctl() { runuser -u "$USER_NAME" -- env HOME="$HOME_DIR" XDG_RUNTIME_DIR="/run/user/$UID_N" \
         DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$UID_N/bus" "$@"; }
client_active() { uctl systemctl --user is-active --quiet foundry-client.service 2>/dev/null; }
provision_src() {   # where `foundry-client provision` comes from before the release is cloned
    local d
    for d in "$SOURCE" "$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)" /opt/foundry-install/src "$ROOT/app"; do
        if [ -n "$d" ] && [ -f "$d/foundry_client/provision/cli.py" ] && [ -f "$d/install/components.toml" ] \
                && [ -f "$d/foundry_platform/__init__.py" ]; then
            echo "$d"; return 0
        fi
    done
    return 1
}

safe_root() {   # the folder an uninstall deletes from: never /, a system folder or a home
    local r="$1" real h
    [ -n "$r" ] || die "--root is empty: refusing to uninstall (nothing removed)"
    real=$(realpath -m -- "$r" 2>/dev/null || echo "$r")
    case "$real" in
        /|/root|/home|/srv|/opt|/usr|/usr/*|/etc|/etc/*|/var|/var/lib|/bin|/sbin|/lib|/lib64|/boot|/dev|/dev/*|/proc|/proc/*|/sys|/sys/*|/tmp|/mnt|/media)
            die "refusing to uninstall from $real (a system folder): nothing removed" ;;
    esac
    while IFS= read -r h; do
        if [ -n "$h" ] && [ "$real" = "$(realpath -m -- "$h" 2>/dev/null || echo "$h")" ]; then
            die "refusing to uninstall from $real (a home folder): nothing removed"
        fi
    done < <(getent passwd | cut -d: -f6)
    [ -d "$real/config" ] || [ -d "$real/app/.git" ] \
        || die "$real does not look like a Foundry root (no config/ or app/.git in it): nothing removed"
}

if [ "$MODE" = uninstall ]; then
    safe_root "$ROOT"
    ROOT=$(realpath -m -- "$ROOT")
    HOME_DIR=""
    if id "$USER_NAME" >/dev/null 2>&1; then HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6); fi
    GONE=("$ROOT/app" "$ROOT/venv")
    if [ "$UN_STATE" = delete-state ]; then
        GONE+=("$ROOT/state" "$ROOT/config" "$ROOT/profiles")
        if [ -n "$HOME_DIR" ]; then GONE+=("$HOME_DIR/.config/foundry-client"); fi
    fi
    if [ "$UN_GAME" = delete-game ]; then GONE+=("$ROOT/game"); fi
    echo
    echo "Uninstalling Foundry from this machine ($ROOT)"
    echo "   state and settings: ${UN_STATE%-state}; the game checkout(s): ${UN_GAME%-game}"
    echo "   these folders are deleted:"
    for g in "${GONE[@]}"; do echo "     $g"; done
    echo "   the tools: only what Foundry installed (provision --uninstall); git, Python and"
    echo "   anything a system package owns stay"
    if [ "$YES" = 0 ]; then
        ANS=""
        [ "$HAVE_TTY" = 1 ] && read -r -p "Type UNINSTALL to go ahead: " ANS < "$TTY"
        [ "$ANS" = UNINSTALL ] || die "stopped, nothing changed (--yes skips this question)"
    fi
    if id "$USER_NAME" >/dev/null 2>&1; then
        UID_N=$(id -u "$USER_NAME")
        uctl systemctl --user stop foundry-client.service 2>/dev/null || true
        if [ -x "$FPY" ]; then
            uctl "$FPY" -m foundry_client remove-service >/dev/null 2>&1 || true
            if [ "$TOOLS" = 1 ]; then
                (cd "$ROOT" && as_user "$FPY" -m foundry_client provision --uninstall --user-only --no-elevate \
                    --components "$COMPONENTS") || warn "removing the per-user tools did not finish"
                (cd "$ROOT" && "$FPY" -m foundry_client provision --uninstall --machine-only \
                    --components "$COMPONENTS") || warn "removing the tools did not finish"
            fi
        else
            warn "no $FPY: the tools stay (remove them yourself)"
        fi
        loginctl disable-linger "$USER_NAME" 2>/dev/null || true
        ok "the Foundry Client service is stopped and removed"
    fi
    rm -rf -- "$ROOT/app" "$ROOT/venv" && ok "removed $ROOT/app and $ROOT/venv"
    if grep -qs "written by install/workstation.sh" /usr/local/bin/foundry-workstation \
            && grep -qsF "FOUNDRY_WS_ROOT='$ROOT' " /usr/local/bin/foundry-workstation; then
        rm -f /usr/local/bin/foundry-workstation && rm -rf -- /usr/local/lib/foundry-workstation \
            && ok "removed /usr/local/bin/foundry-workstation"
    fi
    if [ "$UN_STATE" = delete-state ]; then
        rm -rf -- "$ROOT/state" "$ROOT/config" "$ROOT/profiles"
        [ -n "${HOME_DIR:-}" ] && rm -rf -- "$HOME_DIR/.config/foundry-client"
        ok "removed the state, the settings and the secrets file"
    else
        ok "kept the state and settings ($ROOT/state, $ROOT/config, ~$USER_NAME/.config/foundry-client)"
    fi
    if [ "$UN_GAME" = delete-game ]; then
        rm -rf -- "$ROOT/game" && ok "removed $ROOT/game"
    else
        ok "kept the game checkout(s) in $ROOT/game"
    fi
    echo
    echo "Done. The $USER_NAME user stays (userdel -r $USER_NAME removes it)."
    echo "The router was not told: Access → Machines → Revoke (or Delete) this workstation."
    exit 0
fi

if [ "$IMPORT_ONLY" = 1 ]; then
    id "$USER_NAME" >/dev/null 2>&1 && [ -x "$ROOT/venv/bin/python" ] \
        || die "--import-only needs an installed workstation (run this installer first)"
    HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6); UID_N=$(id -u "$USER_NAME")
    WORK=$(mktemp -d /tmp/foundry-ws.XXXXXX); chown "$USER_NAME" "$WORK"; chmod 700 "$WORK"
    trap 'rm -rf "$WORK"' EXIT
    cp "$IMPORT" "$WORK/import.fwx"; chown "$USER_NAME" "$WORK/import.fwx"
    if [ "$HAVE_TTY" = 1 ]; then read -r -s -p "The export's passphrase (typing is hidden): " PASS < "$TTY"; echo
    else read -r PASS || true; fi
    bold "stopping the Foundry Client"
    uctl systemctl --user stop foundry-client.service 2>/dev/null || true
    bold "importing"
    printf '%s\n' "$PASS" | runuser -u "$USER_NAME" -- env HOME="$HOME_DIR" "$ROOT/venv/bin/python" \
        -m foundry_client workstation import "$WORK/import.fwx" --root "$ROOT" --passphrase-stdin \
        || { uctl systemctl --user start foundry-client.service || true; die "the import failed (the client was started again as it was)"; }
    PASS=""
    bold "starting the Foundry Client"
    uctl systemctl --user start foundry-client.service && ok "started" || warn "start it: systemctl --user start foundry-client (as $USER_NAME)"
    echo; echo "Done. On Access → Machines → Workstations, press Make active for this workstation"
    echo "if the old one did not hand the project over (export --keep-active)."
    exit 0
fi

echo
echo "Foundry workstation installer"
echo "-----------------------------"
REPAIR=0 ; ENROLLED_TXT="" ; IN_SERVICE=0
if [ "$TOOLS_ONLY" = 0 ]; then          # --tools-only (an image build) needs no router or code
# an enrolment already here (client.toml and its coordinator key): repair / upgrade needs no code
if id "$USER_NAME" >/dev/null 2>&1 && [ -x "$FPY" ]; then
    HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
    if ENROLLED_TXT=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation fetch --check 2>/dev/null); then
        IN_SERVICE=1                    # v0.181.312: in service (a re-enrolment too): specs only warn
        if [ "$MODE" = enrol ]; then
            ENROLLED_TXT=""
        else
            [ -n "$ROUTER" ] || ROUTER=$(echo "$ENROLLED_TXT" | "$FPY" -c 'import json,sys; print(json.load(sys.stdin).get("backend_url",""))')
        fi
    else
        ENROLLED_TXT=""
    fi
fi
[ "$MODE" != repair ] || [ -n "$ENROLLED_TXT" ] || die "--repair: this machine is not enrolled yet (run it with a code)"
if [ -z "$ROUTER" ]; then ask ROUTER "Foundry router address (e.g. http://192.168.0.10:11435)" ""; fi
[ -n "$ROUTER" ] || die "no router address (--router http://<router>:11435)"
ROUTER="${ROUTER%/}"
case "$ROUTER" in http://*|https://*) ;; *) ROUTER="http://$ROUTER" ;; esac
# ---- release signature (phase 8, D66): R2b pins the release key here; never taken from the environment
RELEASE_SIGNERS=''
SIGS_FROM=''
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
# this installer must match the router's release (as setup-host.sh): fetch the router's own copy
# and run that one, before the code is asked for (a code works once)
# ---- SHA256SUMS (B11, v0.181.300; the same rule as setup-host.sh)
# The copy, and the pins.env that comes with it, are checked against the release's published
# SHA256SUMS ("<sha256>  <repo path>") before anything runs or reads them; a mismatch stops
# before anything changes. FOUNDRY_SETUP_SHA256=<hex> pins the copy by hand. From v0.181.300 on
# every release publishes SHA256SUMS, so none read (network, rate limit, a release still being
# built) stops too, unless FOUNDRY_ALLOW_UNVERIFIED=1; an older release has none: warn and run.
SUMS_FROM=0.181.300
SUMS_TEXT="" ; SUMS_READ=""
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
sums_load() {                   # sums_load <release>: SUMS_TEXT, read once
    [ "$SUMS_READ" = "$1" ] && return 0
    if [ -n "$RELEASE_SIGNERS" ]; then
        # a key is pinned: check the exact bytes downloaded, then read that file's text (a
        # release before SIGS_FROM is checked even when it has no SHA256SUMS)
        local sd; sd=$(mktemp -d) || die "cannot make a temp folder for v$1's SHA256SUMS: stopped, nothing changed"
        SUMS_TEXT=""
        curl -fsSL -m 20 --max-filesize 1048576 -o "$sd/SHA256SUMS" "https://github.com/Vipast82/foundry-router/releases/download/v$1/SHA256SUMS" 2>/dev/null \
            || rm -f "$sd/SHA256SUMS"
        ( sums_sig_check "$1" "$sd/SHA256SUMS" ) || { rm -rf "$sd"; exit 1; }
        if [ -f "$sd/SHA256SUMS" ]; then SUMS_TEXT=$(< "$sd/SHA256SUMS"); fi
        rm -rf "$sd"
    else
        SUMS_TEXT=$(curl -fsSL -m 20 "https://github.com/Vipast82/foundry-router/releases/download/v$1/SHA256SUMS" 2>/dev/null || true)
    fi
    SUMS_READ="$1"
}
verify_file() {                 # verify_file <file> <release> <repo path> [<hex> pinned by hand]
    local file="$1" rv="$2" path="$3" want="${4:-}" got
    if [ -z "$want" ]; then
        sums_load "$rv"
        want=$(printf '%s\n' "$SUMS_TEXT" | awk -v p="$path" -v b="${path##*/}" \
               '{f=$2; sub(/^\*/, "", f)} f == p || f == b {print $1; exit}' || true)
    fi
    if [ -z "$want" ]; then
        if rel_ge "$rv" "$SUMS_FROM"; then
            if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" = 1 ]; then
                warn "!!! v$rv's $path is NOT VERIFIED: its SHA256SUMS could not be read, and"
                warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
                return 0
            fi
            die "cannot read v$rv's SHA256SUMS to check its $path: stopped, nothing changed. Try again in a few minutes (a release's files appear a few minutes after its tag), pin the installer's hash with FOUNDRY_SETUP_SHA256=<hex>, or run unverified with FOUNDRY_ALLOW_UNVERIFIED=1"
        fi
        warn "v$rv publishes no SHA-256 for $path (releases before v$SUMS_FROM): using it on GitHub's TLS alone"
        return 0
    fi
    command -v sha256sum >/dev/null 2>&1 || die "cannot check v$rv's $path against its SHA-256 (no sha256sum)"
    got=$(sha256sum "$file" | cut -d' ' -f1)
    [ "${got,,}" = "${want,,}" ] \
        || die "v$rv's $path has SHA-256 $got, not the published $want: stopped, nothing changed"
    ok "v$rv's $path matches its published SHA-256"
}
verify_copy() {                 # verify_copy <file> <release>: the installer itself
    verify_file "$1" "$2" install/workstation.sh "${FOUNDRY_SETUP_SHA256:-}"
}
verify_pins() {                 # verify_pins <file> <release>: before anything reads it
    sums_load "$2"
    if [ -z "$SUMS_TEXT" ] && rel_ge "$2" "$SUMS_FROM"; then
        # no SHA256SUMS, and the installer ran by hand (FOUNDRY_SETUP_SHA256 or
        # FOUNDRY_ALLOW_UNVERIFIED): this release's installer reads its pins from its own
        # checkout, so an unchecked pins.env is simply left out
        rm -f "$1"; warn "v$2's pins.env could not be checked: left out"
        return 0
    fi
    verify_file "$1" "$2" install/pins.env || { rm -f "$1"; return 1; }
}
# ---- end SHA256SUMS
if [ -z "${FOUNDRY_SETUP_MATCHED:-}" ] && [ -z "${FOUNDRY_REPO:-}" ] && command -v curl >/dev/null 2>&1; then
    RV=$(curl -fsS -m 10 -k "$ROUTER/health" 2>/dev/null | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' || true)
    # v0.181.358: /health is read with -k (before any certificate check), and its answer goes into
    # the download's URL: a release number only (an empty answer: no router, this copy goes on)
    if [ -n "$RV" ] && ! [[ "$RV" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]; then
        RV="${RV:0:40}"
        die "the router's release is not a release number (n.n.n): ${RV//[![:print:]]/?}"
    fi
    NEWDIR=$(mktemp -d /tmp/workstation.XXXXXX); NEW="$NEWDIR/workstation.sh"   # private (mode 700)
    if [ -n "$RV" ] && curl -fsSLo "$NEW" \
            "https://raw.githubusercontent.com/Vipast82/foundry-router/v$RV/install/workstation.sh" \
            && ! cmp -s "$NEW" "$0"; then
        verify_copy "$NEW" "$RV"
        echo "   this installer is not the router's (v$RV): running v$RV's installer"
        # its pins come with it (an older release has none: its own lines hold them), checked
        # against the same SHA256SUMS before that installer reads them (as root)
        if curl -fsSLo "$NEWDIR/pins.env" \
                "https://raw.githubusercontent.com/Vipast82/foundry-router/v$RV/install/pins.env" 2>/dev/null; then
            verify_pins "$NEWDIR/pins.env" "$RV"
        else
            rm -f "$NEWDIR/pins.env"
        fi
        FOUNDRY_SETUP_MATCHED=1 exec bash "$NEW" "${ORIG_ARGS[@]}" --router "$ROUTER"
    fi
    rm -rf "$NEWDIR"
fi
if [ "$MODE" = repair ]; then
    REPAIR=1
elif [ "$CODE_STDIN" = 1 ]; then
    read -r CODE || true                   # a last line without a newline still counts
elif [ "$HAVE_TTY" = 1 ]; then
    if [ -n "$ENROLLED_TXT" ]; then
        echo "   this machine is enrolled ($(echo "$ENROLLED_TXT" | "$FPY" -c 'import json,sys; print(", ".join(json.load(sys.stdin)["projects"]) or "?")'))"
        read -r -s -p "Enrollment code (another project, or New code to re-enrol), or Enter to repair / upgrade: " CODE < "$TTY"; echo
    else
        read -r -s -p "Enrollment code from Access → Machines (typing is hidden): " CODE < "$TTY"; echo
    fi
fi
if [ "$REPAIR" = 0 ] && [ -z "$CODE" ]; then
    [ -n "$ENROLLED_TXT" ] || die "no enrollment code"
    REPAIR=1
fi
fi

bold "1/6 packages and the $USER_NAME user"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl git openssh-client python3 python3-venv python3-pip \
    xz-utils unzip procps >/dev/null
if ! id "$USER_NAME" >/dev/null 2>&1; then
    # uid 1000 stays free for the Studio slot image's `studio` user
    useradd -m -s /bin/bash -K UID_MIN=1001 "$USER_NAME"
fi
HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
UID_N=$(id -u "$USER_NAME")
install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$ROOT" "$ROOT/game" "$ROOT/state" "$ROOT/config"
ok "user $USER_NAME (uid $UID_N); everything under $ROOT"
if [ "$TOOLS_ONLY" = 1 ]; then
    if [ "$TOOLS" = 1 ]; then
        SRC=$(provision_src) || die "--tools-only needs the provisioner: --source <a Foundry checkout>, or run the script from one"
        bold "the tools (install/components.toml, from $SRC)"
        (cd "$SRC" && PYTHONPATH="$SRC" python3 -m foundry_client provision --apply --components "$COMPONENTS") \
            || die "the tools did not all install (see the FAIL lines above)"
    fi
    ok "--tools-only: packages and tools are in; enrol later by running this again without it"
    exit 0
fi

WORK=$(mktemp -d /tmp/foundry-ws.XXXXXX); chown "$USER_NAME" "$WORK"; chmod 700 "$WORK"
ENROLL="$WORK/enroll.json"
# the enrollment answer holds the keys until they are stored: never left behind
trap 'rm -rf "$WORK"' EXIT
API="$WORK/api.py"
cat > "$API" <<'PY'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse
def _owner_fields():
    # D28 (v0.181.323): whose Foundry client this PC already runs, so the router refuses
    # another user's code before it is spent (the same file foundry_client writes)
    p = os.environ.get("FOUNDRY_CLIENT_CONFIG") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"),
        "foundry-client", "client.toml")
    try:
        with open(os.path.join(os.path.dirname(p), "machine-owner"), encoding="utf-8") as f:
            had = f.read().strip()[:40]
    except OSError:
        had = ""
    try:                 # enrolled = a [workspace] project in client.toml (written at enrolment;
        with open(p, encoding="utf-8") as f:    # the client's first run writes none)
            enrolled = any(l.split("=")[0].strip() == "project"
                           and l.split("=", 1)[1].strip().strip('"\'') for l in f if "=" in l)
    except OSError:
        enrolled = False
    return {"machine_owner": had, "has_client": enrolled}
cmd = sys.argv[1]
if cmd == "enroll":
    router, out, fp = os.environ["ROUTER"], os.environ["OUT"], os.environ.get("FINGERPRINT", "")
    u = urllib.parse.urlsplit(router)
    try:
        if u.scheme == "https":
            ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
            c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
            c.connect()
            got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
            got = ":".join(got[i:i + 2] for i in range(0, len(got), 2))
            if fp and fp.replace(":", "").upper() != got.replace(":", ""):
                sys.exit(f"\n✗ the router's certificate is {got}, not the one expected: stopped")
            if not fp:
                print(f"   router certificate SHA-256: {got}")
                if input("   Same as Access → Secrets → Transport shows? [y/N] ").strip().lower() != "y":
                    sys.exit("\n✗ stopped: certificate not confirmed")
        else:
            c, got = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30), ""
        c.request("POST", "/v1/foundry/enroll",
                  json.dumps({"code": os.environ["CODE"], "hostname": socket.gethostname(),
                              **_owner_fields()}),
                  {"Content-Type": "application/json", "User-Agent": "foundry-workstation-installer/1"})
        r = c.getresponse(); raw = r.read()
    except OSError as e:
        sys.exit(f"\n✗ cannot reach the router at {router} ({e})")
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    if r.status != 200:
        e = data.get("error") or {}
        sys.exit("\n✗ the router refused the code: "
                 + ((e.get("message") if isinstance(e, dict) else str(e)) or f"HTTP {r.status}"))
    if data.get("kind") != "workstation":
        sys.exit("\n✗ this code is for a Studio slot, not a workstation (use setup-host.sh)")
    data["router"] = router
    data.setdefault("router_http", router if u.scheme == "http" else "")
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    kept = data.get("keys_kept") or []
    print(f"   ✓ {'project added' if kept else 'enrolled'}: {data['machine']} for {data['project']}; "
          f"router v{data['router_version']}" + (f" (keys kept: {len(kept)})" if kept else ""))
elif cmd == "get":
    d = json.load(open(os.environ["OUT"]))
    for k in sys.argv[2].split("."):
        d = d.get(k) if isinstance(d, dict) else None
    print(" ".join(str(x) for x in d) if isinstance(d, list) else ("" if d is None else d))
PY
py() { OUT="$ENROLL" python3 "$API" "$@"; }
if [ "$REPAIR" = 1 ]; then
    bold "2/6 repairing / upgrading with this machine's enrolment (no code)"
    chown "$USER_NAME" "$WORK"
    (cd "$ROOT" && as_user "$FPY" -m foundry_client workstation fetch --out "$ENROLL" --router "$ROUTER" \
        ${FINGERPRINT:+--fingerprint "$FINGERPRINT"} ${WANT_PROJECT:+--project "$WANT_PROJECT"} >/dev/null) \
        || die "could not read this machine's enrolment from the router (revoked? run this again with a New code)"
    ok "enrolment read again: $(py get machine) for $(py get project); router v$(py get router_version)"
else
    bold "2/6 enrolling with the router"
    umask 077
    # FOUNDRY_CLIENT_CONFIG: the workstation user's client.toml (D28 reads whose client it is;
    # this runs as root)
    FOUNDRY_CLIENT_CONFIG="${FOUNDRY_CLIENT_CONFIG:-$HOME_DIR/.config/foundry-client/client.toml}" \
        CODE="$CODE" ROUTER="$ROUTER" FINGERPRINT="$FINGERPRINT" OUT="$ENROLL" python3 "$API" enroll
    umask 022
fi
CODE=""
chown "$USER_NAME" "$ENROLL"
NAME="$(py get machine)"; PROJECT="$(py get project)"; VERSION="$(py get router_version)"
CLONE="$(py get game.clone_url)"; BRANCH="$(py get game.branch)"; STUDIO_SLOT="$(py get studio.slot)"
CLIENTS="$(py get coding_clients)"
GAME="$ROOT/game/$PROJECT"

bold "3/6 Foundry v$VERSION, the game, the settings"
UPDATING=""
if [ ! -d "$ROOT/app/.git" ]; then
    as_user git -c advice.detachedHead=false clone -q --branch "v$VERSION" -- "$REPO" "$ROOT/app" \
        || die "cannot download Foundry v$VERSION"
elif [ "$(as_user git -C "$ROOT/app" describe --tags --exact-match 2>/dev/null || true)" = "v$VERSION" ]; then
    ok "Foundry is at v$VERSION already"
elif client_active; then
    # the coordinator runs from this checkout: the client's own update moves it at a gap in
    # the work (restarting the coordinator and the client, rolling back on a failure)
    if UP=$(cd "$ROOT/app" && as_user "$FPY" -m foundry_client workstation update --tag "v$VERSION" 2>&1); then
        UPDATING="v$VERSION"
        ok "the running client moves Foundry to v$VERSION at the next gap (Client page → Update)"
    else
        warn "the client's update to v$VERSION did not start ($UP): the checkout stays where it is"
        warn "while the coordinator runs; stop the client (systemctl --user stop foundry-client as $USER_NAME) and run this again"
    fi
else
    as_user git -C "$ROOT/app" fetch -q -f "$REPO" "+refs/tags/v$VERSION:refs/tags/v$VERSION" \
        || die "cannot download Foundry v$VERSION"
    as_user git -C "$ROOT/app" -c advice.detachedHead=false checkout -q --force "v$VERSION"
fi
if [ ! -x "$ROOT/venv/bin/python" ]; then as_user python3 -m venv "$ROOT/venv"; fi
if [ -z "$UPDATING" ]; then
    as_user "$ROOT/venv/bin/pip" install -q --upgrade pip >/dev/null
    as_user "$ROOT/venv/bin/pip" install -q -e "$ROOT/app[client]" >/dev/null || die "pip install of Foundry failed"
fi
ok "Foundry $(as_user git -C "$ROOT/app" describe --tags) in $ROOT/app (Python in $ROOT/venv)"
if [ -z "$UPDATING" ]; then
    # v0.181.312: this machine against the router's recommended specs (Fleet → Setup). Below the
    # minimum asks first on a new install, on the terminal (--install-anyway answers yes); a
    # machine already in service (repair, update, another project, a re-enrolment) only warns
    bold "recommended specs"
    SPEC_ARGS=(--enrollment "$ENROLL" --root "$ROOT" --router "$ROUTER")
    [ "$INSTALL_ANYWAY" = 1 ] && SPEC_ARGS+=(--install-anyway)
    [ "$IN_SERVICE" = 1 ] && SPEC_ARGS+=(--warn-only)
    [ "$HAVE_TTY" = 1 ] || SPEC_ARGS+=(--no-ask)
    SRC_RC=0
    (cd "$ROOT" && as_user "$FPY" -m foundry_client workstation spec-check "${SPEC_ARGS[@]}") || SRC_RC=$?
    [ "$SRC_RC" != 3 ] || die "below the recommended minimum. The code is used now: make a New code (Access → Machines) and run it again with --install-anyway to install anyway"
fi
# keys -> the secret store, client.toml, the repo key (values never printed)
SUMMARY=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation apply --enrollment "$ENROLL" --root "$ROOT" \
          --secret-store "$STORE") || die "could not store the keys and settings"
sj() { echo "$SUMMARY" | "$FPY" -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
ok "keys $(sj '"stored" if d["keys_changed"] else "kept"') ($(sj 'd["secret_store"] + " store: " + (", ".join(d["secrets_stored"]) or "nothing new")'))"
ok "projects here: $(sj '", ".join(d["projects"])') (default: $(sj 'd["default_project"]'))"
KEYS_CHANGED=$(sj '1 if d["keys_changed"] else 0')
REPO_KIND=$(sj 'd["repo"]["kind"]')
REPO_PATH=$(sj 'd["repo"]["path"]')
REPO_WHY=$(sj 'd["repo"].get("problem","")')
[ -z "$REPO_WHY" ] || warn "repo key: $REPO_WHY"
if [ ! -d "$GAME/.git" ]; then
    if [ "$REPAIR" = 1 ] && [ "$REPO_KIND" = none ]; then
        # the game folder is gone: its repo key once more (the router hands it only on request)
        (cd "$ROOT" && as_user "$FPY" -m foundry_client workstation fetch --out "$ENROLL" --router "$ROUTER" \
            ${FINGERPRINT:+--fingerprint "$FINGERPRINT"} --project "$PROJECT" --repo-key >/dev/null) \
            && SUMMARY=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation apply --enrollment "$ENROLL" \
                         --root "$ROOT" --secret-store "$STORE") \
            && REPO_KIND=$(sj 'd["repo"]["kind"]') && REPO_PATH=$(sj 'd["repo"]["path"]') || true
    fi
    if [ -z "$CLONE" ]; then
        ask CLONE "The game's clone URL (set workspace.clone_url on the router to skip this)" ""
        [ -n "$CLONE" ] || die "no clone URL for $PROJECT"
    fi
    # v0.181.305: the clone and checkout ssh commands (a pinned host key when the router has
    # one) and the push URL come from the summary
    # (only with a pin: with none the commands stay the ones this script always ran)
    KNOWN=$(sj 'd["repo"].get("known_hosts", "")')
    CLONE_SSH=""; CORE_SSH=""
    if [ -n "$KNOWN" ]; then
        CLONE_SSH=$(sj 'd["repo"].get("clone_ssh", "")'); CORE_SSH=$(sj 'd["repo"].get("core_ssh", "")')
    fi
    PUSH_URL=$(sj 'd["repo"].get("push_url", "")')
    GITENV=()
    if [ -n "$CLONE_SSH" ]; then
        GITENV=(GIT_SSH_COMMAND="$CLONE_SSH")
    elif [ "$REPO_KIND" = ssh ]; then
        GITENV=(GIT_SSH_COMMAND="ssh -i $REPO_PATH -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new")
    fi
    GITC=(); [ "$REPO_KIND" = https ] && GITC=(-c credential.helper=store)
    as_user env "${GITENV[@]}" git "${GITC[@]}" clone -q --branch "${BRANCH:-main}" -- "$CLONE" "$GAME" \
        || die "cannot clone $CLONE (a private repo needs workspace.repo_key_secret on the router)"
    if [ -n "$CORE_SSH" ]; then as_user git -C "$GAME" config core.sshCommand "$CORE_SSH"
    elif [ "$REPO_KIND" = ssh ]; then as_user git -C "$GAME" config core.sshCommand "ssh -i $REPO_PATH -o IdentitiesOnly=yes"; fi
    if [ "$REPO_KIND" = https ]; then as_user git -C "$GAME" config credential.helper store; fi
    if [ -n "$PUSH_URL" ]; then as_user git -C "$GAME" config remote.origin.pushurl "$PUSH_URL"; fi
fi
ok "game $PROJECT in $GAME ($(as_user git -C "$GAME" rev-parse --abbrev-ref HEAD))"
PROFILE=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation profile --enrollment "$ENROLL" --root "$ROOT") \
    || die "could not write project.toml / kilo.jsonc"
ok "project.toml and kilo.jsonc ($(echo "$PROFILE" | "$FPY" -c 'import json,sys; w=json.load(sys.stdin)["written"]; print("written: " + ", ".join(w) if w else "kept as they were")'))"
echo "$PROFILE" | "$FPY" -c 'import json,sys; [print("   ! " + p) for p in json.load(sys.stdin).get("problems") or []]'
case " $CLIENTS " in *" opencode "*) ok "coding client: OpenCode (components.opencode on; opencode.jsonc)" ;; esac
if [ "$TOOLS" = 1 ]; then
    # the release's install/components.toml: machine-wide steps as root (apt, /usr/local,
    # /opt), then the per-user ones (the game's rokit.toml tools, Studio plugins) as $USER_NAME
    bold "the tools (install/components.toml)"
    (cd "$ROOT" && "$FPY" -m foundry_client provision --apply --machine-only --components "$COMPONENTS" \
        --enrollment "$ENROLL" --game "$GAME") \
        || warn "some tools did not install (see the FAIL lines above): run this again, or foundry-client provision --apply"
    (cd "$ROOT" && as_user "$FPY" -m foundry_client provision --apply --user-only --no-elevate \
        --components "$COMPONENTS" --enrollment "$ENROLL" --game "$GAME") \
        || warn "some of the game's tools did not install: run 'foundry-client provision --apply' as $USER_NAME"
else
    warn "--skip-tools: no tools installed or checked"
fi

bold "4/6 the work from the old workstation"
if [ -n "$IMPORT" ]; then
    cp "$IMPORT" "$WORK/import.fwx"; chown "$USER_NAME" "$WORK/import.fwx"
    if [ "$HAVE_TTY" = 1 ]; then
        read -r -s -p "The export's passphrase (typing is hidden): " PASS < "$TTY"; echo
    else
        read -r PASS || true
    fi
    printf '%s\n' "$PASS" | as_user "$FPY" -m foundry_client workstation import "$WORK/import.fwx" \
        --root "$ROOT" --passphrase-stdin > "$WORK/import.json" || die "the import failed"
    PASS=""
    "$FPY" - "$WORK/import.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
print(f"   ✓ {r['state_files']} state files, {len(r['branches'])} branches, "
      f"{sum(1 for w in r['worktrees'] if w['ok'])} track worktrees, {r['path_rewrites']} paths rewritten")
for b in r.get("branches_missing") or []:
    print(f"   ! branch {b}: its commit was not in the export")
for p, names in (r.get("kilo_servers_off") or {}).items():
    print(f"   ! {p}/kilo.jsonc: turned off (Windows only): {', '.join(names)}")
PY
else
    ok "nothing to import"
fi

bold "5/6 a Studio for main sprints"
if [ -n "$STUDIO_SLOT" ] && [ "$STUDIO" = 1 ]; then
    SCODE="$(py get studio.code)"
    printf '%s\n' "$SCODE" | FOUNDRY_SETUP_MATCHED=1 bash "$ROOT/app/contrib/studio-slot/proxmox/setup-host.sh" \
        --router "$ROUTER" --code-stdin ${FINGERPRINT:+--fingerprint "$FINGERPRINT"} \
        || warn "the Studio slot installer stopped: run it again with a New code for $STUDIO_SLOT"
    SCODE=""
    echo "   For main sprints to use it: Automation → Settings → studio.main_slot = $STUDIO_SLOT"
elif [ -n "$STUDIO_SLOT" ]; then
    warn "--no-studio: $STUDIO_SLOT is on the router but not installed here"
elif [ "$REPAIR" = 1 ]; then
    ok "a Studio slot here stays as installed (repair it with setup-host.sh, no code needed)"
else
    ok "none (main sprints use a Studio slot or another PC's Studio)"
fi

bold "6/6 the Foundry Client service"
rm -f "$ENROLL"
# v0.181.313: one command for update / repair / status / uninstall from now on. Root runs it,
# so it runs root-owned copies of this release's scripts, never the foundry user's checkout.
FW_LIB=/usr/local/lib/foundry-workstation
if [ -f "$ROOT/app/install/foundry-workstation.sh" ] && case "$ROOT" in *"'"*) false ;; *) true ;; esac; then
    if install -d -m 755 -o root -g root "$FW_LIB" \
        && install -m 644 -o root -g root "$ROOT/app/install/foundry-workstation.sh" "$FW_LIB/foundry-workstation.sh" \
        && install -m 644 -o root -g root "$ROOT/app/install/workstation.sh" "$FW_LIB/workstation.sh" \
        && printf '#!/bin/sh\n# written by install/workstation.sh (v0.181.313)\nFOUNDRY_WS_ROOT=%s exec bash %s "$@"\n' \
            "'$ROOT'" "$FW_LIB/foundry-workstation.sh" > /usr/local/bin/foundry-workstation.new \
        && chmod 755 /usr/local/bin/foundry-workstation.new \
        && mv -f /usr/local/bin/foundry-workstation.new /usr/local/bin/foundry-workstation; then
        ok "foundry-workstation update | repair | status | uninstall (from now on)"
    else
        warn "could not write /usr/local/bin/foundry-workstation (run install/foundry-workstation.sh from $ROOT/app)"
    fi
fi
if [ "$START" = 0 ]; then
    echo "--no-start: stopped before the service. Start it with:"
    echo "   loginctl enable-linger $USER_NAME; runuser -l $USER_NAME -c '$FPY -m foundry_client install-service'"
    exit 0
fi
loginctl enable-linger "$USER_NAME" 2>/dev/null || warn "loginctl enable-linger failed: the service starts only while $USER_NAME is signed in"
for _ in $(seq 1 20); do [ -S "/run/user/$UID_N/bus" ] && break; sleep 1; done
WAS_ACTIVE=0; if client_active; then WAS_ACTIVE=1; fi
uctl "$FPY" -m foundry_client install-service >/dev/null || die "could not install the systemd service"
if [ "$WAS_ACTIVE" = 1 ] && [ "$KEYS_CHANGED" = 1 ]; then
    # (re-)enrolled: the old keys are revoked; the client and everything it started (the
    # coordinator, Kilo, OpenCode) start again with the new ones
    uctl systemctl --user restart foundry-client.service && ok "the running client restarted with the new keys" \
        || warn "could not restart the client: systemctl --user restart foundry-client (as $USER_NAME)"
fi
up=0
for _ in $(seq 1 45); do
    if uctl "$FPY" -m foundry_client status >/dev/null 2>&1 || uctl "$FPY" -m foundry_client status 2>&1 | grep -q Coordinator; then up=1; break; fi
    sleep 2
done
[ "$up" = 1 ] && ok "foundry-client.service is running" || warn "the client did not answer yet: journalctl --user -u foundry-client (as $USER_NAME)"
DEFAULT_PROJECT=$(sj 'd["default_project"]')
if [ "$PROJECT" = "$DEFAULT_PROJECT" ]; then
    uctl "$FPY" -m foundry_client apply-kilo-config --no-reload >/dev/null 2>&1 && ok "Kilo's role rules written into kilo.jsonc" \
        || warn "apply-kilo-config failed: run it as $USER_NAME once the client is up"
else
    # another project of this install: the coordinator's own generator on that project's file
    (cd "$ROOT/app" && as_user "$FPY" -m foundry_client coordinator --state "$ROOT/state" \
        --profiles "$ROOT/app/foundry_coordinator/projects" kilo-config "$PROJECT" \
        --path "$GAME/kilo.jsonc" --apply >/dev/null 2>&1) && ok "Kilo's role rules written into $GAME/kilo.jsonc" \
        || warn "kilo-config for $PROJECT failed: run it as $USER_NAME once the client is up"
fi
echo
uctl "$FPY" -m foundry_client doctor || true
IP=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
CPORT=$(uctl "$FPY" -c 'from foundry_client import config; print(int(config.peek()["client"].get("api_port") or 47811))' 2>/dev/null || true)
case "$CPORT" in ''|*[!0-9]*) CPORT=47811 ;; esac
cat <<EOF

$(printf '\033[1m')Done: $NAME is installed for $PROJECT.$(printf '\033[0m')

  Client page   ssh -L $CPORT:127.0.0.1:$CPORT $USER_NAME@${IP:-this-machine}, then http://localhost:$CPORT/
  Status        runuser -l $USER_NAME -c '$FPY -m foundry_client status'
  Active?       Access → Machines → Workstations: if another workstation still runs $PROJECT,
                this one is on standby until you press Make active there.
  Repair        run this installer again and press Enter at the code (no code needed)
  Reinstall     run it with a new code (Access → Machines → New code): fresh keys
EOF
