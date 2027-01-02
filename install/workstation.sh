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
#      What root runs (the machine-wide tools, the Studio slot installer, foundry-workstation)
#      comes from root's own copy of the release in /usr/local/lib/foundry-workstation/src,
#      checked against the signed SHA256SUMS; never from <root>/app or <root>/venv, which the
#      `foundry` user can change (v0.181.366);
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
#   --fingerprint SHA256  the router's HTTPS certificate (an https router with its own
#                         certificate; without it, one this machine trusts by itself is needed,
#                         as a DNS name with a public certificate has, else it asks). "none", with
#                         --router https://<name>: forget the stored one and move this machine there
#   --root DIR            where everything lives (default /srv/foundry)
#   --repair              no code: repair / upgrade with this machine's enrolment
#   --reenrol             ask for a code even on an enrolled machine (fresh keys)
#   --project ID          with --repair: which of this machine's projects (default: its first)
#   --full-copy           clone the game with its whole history, also when another workstation
#                         has it (else this one takes the recent history: Fleet names the full copy)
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
ROOT_FROM="$REPO" ; ROOT_SRC_OK=""     # root's own copy of the release comes from here (v0.181.366)
case "$ROOT_FROM" in /*|*://*|*@*:*) ;; *) [ ! -d "$ROOT_FROM" ] || ROOT_FROM="$(cd "$ROOT_FROM" && pwd)" ;; esac
ROUTER_FROM=""                         # given (option or typed) | record (root's) | user (the foundry user's settings)
ROOT=/srv/foundry ; ROUTER="" ; CODE="" ; FINGERPRINT="" ; CODE_STDIN=0 ; IMPORT=""
STORE=file ; FULL_COPY=0 ; STUDIO=1 ; TOOLS=1 ; START=1 ; IMPORT_ONLY=0 ; MODE=auto ; WANT_PROJECT=""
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
        --full-copy) FULL_COPY=1; shift ;;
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
        -h|--help) awk 'NR > 1 && /^set -euo pipefail/ {exit} NR > 1' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done
# v0.181.379: "none" = this machine moves to a router address with a trusted certificate: the stored
# fingerprint is forgotten and its files follow the address (workstation move-router, below)
MOVE=0 ; NO_PIN=0 ; CHECK_TXT=""
if [ "$FINGERPRINT" = none ]; then
    FINGERPRINT="" ; MOVE=1 ; NO_PIN=1      # and only the normal check decides: nothing is asked
    [ -n "$ROUTER" ] || { echo "--fingerprint none goes with your router's DNS name: --router https://<name>" >&2; exit 1; }
fi
export NO_PIN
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
# v0.181.366: root never runs, imports or installs a file the foundry user can change. The
# checkout (<root>/app), its venv and this run's work folder belong to that user (and to the
# agents it runs), so root takes what it runs from ROOT_SRC: its own copy of the release, cloned
# by root and checked against the commit in the release's signed SHA256SUMS (root_src below).
# Root's Python is the system python3, never the venv's, from / (so -c and - put no folder of
# that user's on sys.path) and without a user site (rpy).
ROOT_SRC=/usr/local/lib/foundry-workstation/src
# the first release whose installer keeps root off that user's files: root runs no older one
ROOT_SAFE_FROM=0.181.366
# the router this machine was enrolled with, as root used it (the foundry user's client.toml can
# name another one: a repair, an update and a code for another project use this one)
ROUTER_REC=/usr/local/lib/foundry-workstation/router.env
rpy() { (cd / && python3 -s "$@"); }
src_py() {   # src_py <args>: `foundry_client <args>` from ROOT_SRC, on the system Python
    rpy -c 'import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module("foundry_client", run_name="__main__", alter_sys=True)' "$ROOT_SRC" "$@"
}
as_user() { runuser -u "$USER_NAME" -- env HOME="$HOME_DIR" "$@"; }
uctl() { runuser -u "$USER_NAME" -- env HOME="$HOME_DIR" XDG_RUNTIME_DIR="/run/user/$UID_N" \
         DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$UID_N/bus" "$@"; }
client_active() { uctl systemctl --user is-active --quiet foundry-client.service 2>/dev/null; }
provision_src() {   # where `foundry-client provision` comes from before the release is cloned
    # (root runs it: never <root>/app, which the foundry user can change; v0.181.366)
    local d
    for d in "$SOURCE" "$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)" /opt/foundry-install/src "$ROOT_SRC"; do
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
        WAS_ACTIVE=0; if client_active; then WAS_ACTIVE=1; fi
        uctl systemctl --user stop foundry-client.service 2>/dev/null || true
        if [ -x "$FPY" ] && [ "$TOOLS" = 1 ]; then
            # v0.181.435: a tool in use is never removed, and without Foundry nothing removes it
            # later: said before anything is deleted (the plan; exit 3 = a tool is in use)
            USE_RC=0
            (cd "$ROOT" && as_user "$FPY" -m foundry_client provision --uninstall --dry-run \
                --components "$COMPONENTS") || USE_RC=$?
            if [ "$USE_RC" = 3 ]; then
                warn "the tools marked 'stays' above are still in use, also without the service. They would stay"
                warn "on this machine, and Foundry could not remove them later"
                start_again() {
                    [ "$WAS_ACTIVE" = 0 ] || uctl systemctl --user start foundry-client.service \
                        || warn "the Foundry Client could not be started again: start the service foundry-client of $USER_NAME yourself"
                }
                ANS=""
                trap 'echo; start_again; die "stopped, nothing was deleted"' INT TERM
                [ "$YES" = 0 ] && [ "$HAVE_TTY" = 1 ] && read -r -p "Type KEEP to go on and leave them here: " ANS < "$TTY" || true
                trap - INT TERM
                if [ "$ANS" != KEEP ]; then
                    start_again
                    die "stopped, nothing was deleted. Stop what uses them and run this again, or add --skip-tools to keep the tools"
                fi
            fi
        fi
        if [ -x "$FPY" ]; then
            uctl "$FPY" -m foundry_client remove-service >/dev/null 2>&1 || true
            if [ "$TOOLS" = 1 ]; then
                (cd "$ROOT" && as_user "$FPY" -m foundry_client provision --uninstall --user-only --no-elevate \
                    --components "$COMPONENTS") || warn "removing the per-user tools did not finish"
                if [ -f "$ROOT_SRC/foundry_client/provision/cli.py" ]; then
                    # (the settings of $USER_NAME say what runs now, as in the install step)
                    (FOUNDRY_CLIENT_CONFIG="$HOME_DIR/.config/foundry-client/client.toml" \
                        src_py provision --uninstall --machine-only \
                        --components "$COMPONENTS") || warn "removing the tools did not finish"
                else
                    # an install before v0.181.366 has no root-owned copy; the checkout's code is
                    # not run as root
                    warn "the machine-wide tools stay (no root-owned copy of Foundry in $ROOT_SRC): remove them yourself"
                fi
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
    as_user tee "$WORK/import.fwx" >/dev/null < "$IMPORT"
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
if [ -n "$ROUTER" ]; then
    ROUTER_FROM=given
    if [ -n "${FOUNDRY_SETUP_MATCHED:-}" ]; then
        # handed over by another installer: from v0.181.366 on it says where the address came
        # from; an older one may have read it from the foundry user's settings (decided below)
        case "${FOUNDRY_ROUTER_FROM:-}" in given|record|user) ROUTER_FROM="$FOUNDRY_ROUTER_FROM" ;; *) ROUTER_FROM=handed ;; esac
    fi
fi
REC_ROUTER="" ; REC_FP=""
if [ -f "$ROUTER_REC" ] && [ ! -L "$ROUTER_REC" ]; then
    REC_ROUTER=$(sed -n 's/^ROUTER=//p' "$ROUTER_REC" | head -n 1)
    REC_FP=$(sed -n 's/^FINGERPRINT=//p' "$ROUTER_REC" | head -n 1)
    re='^https?://([A-Za-z0-9._%-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?/?$'
    if ! [[ "$REC_ROUTER" =~ $re ]] || ! [[ "$REC_FP" =~ ^[0-9A-Fa-f:]*$ ]]; then
        warn "$ROUTER_REC is not readable as a router address: not used"
        REC_ROUTER="" ; REC_FP=""
    fi
fi
if [ "$TOOLS_ONLY" = 0 ]; then          # --tools-only (an image build) needs no router or code
# an enrolment already here (client.toml and its coordinator key): repair / upgrade needs no code
if id "$USER_NAME" >/dev/null 2>&1 && [ -x "$FPY" ]; then
    HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
    if ENROLLED_TXT=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation fetch --check 2>/dev/null); then
        CHECK_TXT="$ENROLLED_TXT"
        IN_SERVICE=1                    # v0.181.312: in service (a re-enrolment too): specs only warn
        if [ "$MODE" = enrol ]; then
            ENROLLED_TXT=""
        else
            # root's own record of the router (v0.181.366), only on a machine enrolled already
            if [ -z "$ROUTER" ] && [ -z "$FINGERPRINT" ] && [ -n "$REC_ROUTER" ]; then
                ROUTER="$REC_ROUTER" ; FINGERPRINT="$REC_FP" ; ROUTER_FROM=record
            fi
            # no record of root's (an install before v0.181.366): the pinned https address it
            # knows (only when that answered just now), else as before. The foundry user can
            # change these, so root sends no code there and runs no Studio slot installer for it
            if [ -z "$ROUTER" ] && [ -z "$FINGERPRINT" ]; then
                ROUTER=$(echo "$ENROLLED_TXT" | rpy -c 'import json,sys; print(json.load(sys.stdin).get("router_https",""))')
                [ -z "$ROUTER" ] || FINGERPRINT=$(echo "$ENROLLED_TXT" | rpy -c 'import json,sys; print(json.load(sys.stdin).get("router_fingerprint",""))')
            fi
            [ -n "$ROUTER" ] || ROUTER=$(echo "$ENROLLED_TXT" | rpy -c 'import json,sys; print(json.load(sys.stdin).get("backend_url",""))')
            [ -z "$ROUTER" ] || [ -n "$ROUTER_FROM" ] || ROUTER_FROM=user
        fi
    else
        ENROLLED_TXT=""
    fi
fi
[ "$MODE" != repair ] || [ -n "$ENROLLED_TXT" ] || die "--repair: this machine is not enrolled yet (run it with a code)"
if [ "$ROUTER_FROM" = handed ]; then
    # an installer before v0.181.366 handed over: on a machine in service its address may be the
    # foundry user's; root's own record, or a machine with no such user yet, count as given
    if [ -n "$REC_ROUTER" ] && [ "${ROUTER%/}" = "${REC_ROUTER%/}" ]; then ROUTER_FROM=record
    elif [ "$IN_SERVICE" = 1 ] && [ "$MODE" != enrol ]; then ROUTER_FROM=user   # --reenrol reads no settings
    else ROUTER_FROM=given; fi
fi
if [ -z "$ROUTER" ]; then ask ROUTER "Foundry router address (e.g. http://192.168.0.10:11435)" ""; ROUTER_FROM=given; fi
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
if [ "$MOVE" = 1 ]; then
    case "$ROUTER" in https://*) ;; *) die "--fingerprint none goes with your router's DNS name: --router https://<name>" ;; esac
fi
case "$ROUTER" in https://*) ;; *)
    [ -z "$FINGERPRINT" ] || warn "--fingerprint counts only with the router's https address (--router https://<router>:11436): not used" ;;
esac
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
FIRST_RV=""
signed_first() {                # sets FIRST_RV: the router's release, signed (v0.181.366)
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
    FIRST_RV="$rv"
}
# this installer must match the router's release (as setup-host.sh): fetch the router's own copy
# and run that one, before the code is asked for (a code works once)
# This installer's own newer copy and its SHA256SUMS always come from GitHub: no router is trusted yet.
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
root_src() {                    # root_src <release>: ROOT_SRC holds v<release>, else 1 (a warning)
    # Root clones it itself (GitHub, or FOUNDRY_REPO given by hand), never from the foundry user's
    # checkout or a folder that user made, and checks its commit against the @commit line of the
    # release's SHA256SUMS, whose signature sums_load checked. Kept while it is that commit.
    local rv="$1" want="" have="" new sums=""
    # the release number comes from the enrolment file, which the foundry user's own code writes
    # on a repair: a release number only (the signed SHA256SUMS then names that release's commit)
    if ! [[ "$rv" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]; then
        rv="${rv:0:40}"
        warn "the release ${rv//[![:print:]]/?} is not a release number (n.n.n): root has no copy of it to run"
        return 1
    fi
    [ "$ROOT_SRC_OK" = "$rv" ] && return 0
    if ! rel_ge "$rv" "$ROOT_SAFE_FROM"; then
        warn "v$rv is older than v$ROOT_SAFE_FROM (its scripts run the $USER_NAME user's files as root): root has no copy of v$rv to run"
        return 1
    fi
    if [ -z "${FOUNDRY_REPO:-}" ]; then
        # in a subshell: sums_load ends the shell when a signature does not verify. Here that is
        # a warning: root then runs nothing of this release (the run may be past the enrolment)
        if ! sums=$(die() { warn "${*%%: stopped*}"; exit 1; }; sums_load "$rv" >&2 && printf '%s\n' "$SUMS_TEXT"); then
            warn "v$rv's SHA256SUMS did not pass its signature check (above): root has no copy of v$rv to run"
            return 1
        fi
        want=$(printf '%s\n' "$sums" | awk '$1 == "@commit" && $2 ~ /^[0-9a-f]+$/ && (length($2) == 40 || length($2) == 64) {print $2; exit}')
        if [ -z "$want" ]; then
            if [ "${FOUNDRY_ALLOW_UNVERIFIED:-}" != 1 ]; then
                warn "v$rv's signed SHA256SUMS (its commit) could not be read: root has no copy of v$rv to run"
                return 1
            fi
            warn "!!! root's own copy of v$rv is NOT VERIFIED: its SHA256SUMS names no commit, and"
            warn "!!! FOUNDRY_ALLOW_UNVERIFIED=1 uses it anyway on GitHub's TLS alone"
        fi
        if [ -n "$want" ] && [ -d "$ROOT_SRC/.git" ]; then
            have=$(git -C "$ROOT_SRC" rev-parse HEAD 2>/dev/null || true)
        fi
    fi
    if [ -z "$have" ] || [ "$have" != "$want" ]; then
        new="$ROOT_SRC.new"
        rm -rf -- "$new"
        install -d -m 755 -o root -g root "${ROOT_SRC%/*}" || { warn "cannot make ${ROOT_SRC%/*}"; return 1; }
        if ! (cd / && git -c advice.detachedHead=false clone -q --no-local --depth 1 --branch "v$rv" -- "$ROOT_FROM" "$new" >/dev/null 2>&1); then
            rm -rf -- "$new"
            warn "cannot download v$rv for root's own copy: root has no copy of v$rv to run"
            return 1
        fi
        have=$(git -C "$new" rev-parse HEAD 2>/dev/null || true)
        if [ -n "$want" ] && [ "$have" != "$want" ]; then
            rm -rf -- "$new"
            warn "v$rv downloaded for root is commit ${have:-?}, not the signed $want: root has no copy of v$rv to run"
            return 1
        fi
        rm -rf -- "$ROOT_SRC" && mv -- "$new" "$ROOT_SRC" || { warn "cannot put root's copy in $ROOT_SRC"; return 1; }
    fi
    ok "root's own copy of v$rv in $ROOT_SRC${want:+ (the commit its SHA256SUMS names)}"
    ROOT_SRC_OK="$rv"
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
    if [ -n "$RV" ] && ! rel_ge "$RV" "$ROOT_SAFE_FROM" \
            && { [ -e "$ROOT" ] || [ -L "$ROOT" ] || [ "$IN_SERVICE" = 1 ] || [ "$ROUTER_FROM" = user ]; }; then
        # v0.181.366: an installer before this one runs the foundry user's checkout and venv as
        # root. A new machine has no such files yet. Here $ROOT is there: that user can empty it,
        # but not remove it (its parent is root's), so its contents decide nothing
        die "the router runs v$RV, older than v$ROOT_SAFE_FROM, whose installer runs the $USER_NAME user's files in $ROOT as root: update the router first. Stopped, nothing changed"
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
        FOUNDRY_SETUP_MATCHED=1 FOUNDRY_ROUTER_FROM="$ROUTER_FROM" exec bash "$NEW" "${ORIG_ARGS[@]}" --router "$ROUTER" \
            ${FINGERPRINT:+--fingerprint "$FINGERPRINT"}
    fi
    rm -rf "$NEWDIR"
fi
if [ "$MODE" = repair ]; then
    REPAIR=1
elif [ "$CODE_STDIN" = 1 ]; then
    read -r CODE || true                   # a last line without a newline still counts
elif [ "$HAVE_TTY" = 1 ]; then
    if [ -n "$ENROLLED_TXT" ]; then
        echo "   this machine is enrolled ($(echo "$ENROLLED_TXT" | rpy -c 'import json,sys; print(", ".join(json.load(sys.stdin)["projects"]) or "?")'))"
        read -r -s -p "Enrollment code (another project, or New code to re-enrol), or Enter to repair / upgrade: " CODE < "$TTY"; echo
    else
        read -r -s -p "Enrollment code from Access → Machines (typing is hidden): " CODE < "$TTY"; echo
    fi
fi
if [ "$REPAIR" = 0 ] && [ -z "$CODE" ]; then
    [ -n "$ENROLLED_TXT" ] || die "no enrollment code"
    REPAIR=1
fi
if [ -n "$CODE" ] && [ "$ROUTER_FROM" = user ]; then
    die "the router address comes from the $USER_NAME user's settings ($ROUTER), which root does not send a code to: run this again with --router <address> (and --fingerprint for https). Stopped, the code is not used"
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
[ ! -L "$ROOT" ] || die "$ROOT is a link: give the folder itself with --root"
install -d -m 755 -o "$USER_NAME" -g "$USER_NAME" "$ROOT"
as_user mkdir -p "$ROOT/game" "$ROOT/state" "$ROOT/config"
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
# v0.181.366: what root runs or reads lives in a folder only root can write. WORK is the foundry
# user's: root reads it only through that user (as_user cat) and writes it only as that user
# (as_user tee), so a link that user puts there is never followed by root
RWORK=$(mktemp -d /tmp/foundry-ws-root.XXXXXX)
ENROLL="$RWORK/enroll.json"            # root's copy (py, the machine-wide tools)
UENROLL="$WORK/enroll.json"            # the foundry user's (its own commands)
take_enroll() { as_user cat "$UENROLL" > "$ENROLL.new" && mv -f "$ENROLL.new" "$ENROLL"; }   # after a `workstation fetch`
give_enroll() {                        # after root's enrolment: the user's copy, no Studio code
    rpy -c 'import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
if isinstance(d.get("studio"), dict):
    d["studio"].pop("code", None)
json.dump(d, sys.stdout)' "$ENROLL" | as_user tee "$UENROLL" >/dev/null
}
# the enrollment answer holds the keys until they are stored: never left behind
trap 'rm -rf "$WORK" "$RWORK"' EXIT
API="$RWORK/api.py"
cat > "$API" <<'PY'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse
def _owner_fields():
    # D28 (v0.181.323): whose Foundry client this PC already runs, so the router refuses
    # another user's code before it is spent (the same file foundry_client writes)
    p = os.environ.get("FOUNDRY_CLIENT_CONFIG") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"),
        "foundry-client", "client.toml")
    def text(path):      # root reads the foundry user's files: a link or a non-file counts as none
        import stat
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a file")
            return f.read(1 << 16)
    try:
        had = text(os.path.join(os.path.dirname(p), "machine-owner")).strip()[:40]
    except OSError:
        had = ""
    try:                 # enrolled = a [workspace] project in client.toml (written at enrolment;
        enrolled = any(l.split("=")[0].strip() == "project"    # the client's first run writes none)
                       and l.split("=", 1)[1].strip().strip('"\'') for l in text(p).splitlines() if "=" in l)
    except OSError:
        enrolled = False
    return {"machine_owner": had, "has_client": enrolled}
def http_said(status):
    # nothing here follows a redirect
    return (f"HTTP {status}, a redirect and not the router's own answer. Does your reverse proxy ask for "
            "its own sign-in? It must leave out the paths that machines use (docs/INSTALL_ROUTER.md, "
            "section 6)" if 300 <= status < 400 else f"HTTP {status}")
def conn(router, fp):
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
        sys.exit(f"\n✗ the router's certificate is {got}, not the one expected: stopped")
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
cmd = sys.argv[1]
if cmd == "enroll":
    router, out, fp = os.environ["ROUTER"], os.environ["OUT"], os.environ.get("FINGERPRINT", "")
    try:
        c, got, trusted = conn(router, fp)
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
                 + ((e.get("message") if isinstance(e, dict) else str(e)) or http_said(r.status)))
    if data.get("kind") != "workstation":
        sys.exit("\n✗ this code is for a Studio slot, not a workstation (use setup-host.sh)")
    # tls_pinned: the certificate this answer was read with, compared or confirmed ("" over http);
    # tls_trusted: the normal check passed. Both always over what the router sent
    data["router"], data["tls_pinned"], data["tls_trusted"] = router, got, trusted
    data.setdefault("router_http", router if router.startswith("http://") else "")
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    kept = data.get("keys_kept") or []
    print(f"   ✓ {'project added' if kept else 'enrolled'}: {data['machine']} for {data['project']}; "
          f"router v{data['router_version']}" + (f" (keys kept: {len(kept)})" if kept else ""))
elif cmd == "pinned":     # pinned <router> <fingerprint>: tls_pinned of a repair answer
    # `workstation fetch` compares an https router with the fingerprint, or (none given) makes the
    # normal check, else it fails; an older client does not write which one. Nothing the router
    # sent counts over plain http
    with open(os.environ["OUT"], encoding="utf-8") as f:
        d = json.load(f)
    fp = sys.argv[3].replace(":", "").strip().upper()
    d["tls_trusted"] = sys.argv[2].startswith("https://") and not fp
    if not sys.argv[2].startswith("https://") or not fp:
        d["tls_pinned"] = ""
    else:
        d["tls_pinned"] = ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))
    with open(os.environ["OUT"], "w", encoding="utf-8") as f:
        json.dump(d, f)
elif cmd == "sources":                  # the router's release source list, for a pipe only
    print(json.dumps(json.load(open(os.environ["OUT"])).get("release_sources") or {}))
elif cmd == "get":
    d = json.load(open(os.environ["OUT"]))
    for k in sys.argv[2].split("."):
        d = d.get(k) if isinstance(d, dict) else None
    print(" ".join(str(x) for x in d) if isinstance(d, list) else ("" if d is None else d))
PY
py() { OUT="$ENROLL" rpy "$API" "$@"; }
# the foundry user's own copy, for what runs as that user (written as that user)
as_user tee "$WORK/api.py" >/dev/null < "$API"
pinned() { as_user OUT="$UENROLL" python3 "$WORK/api.py" pinned "$ROUTER" "$FINGERPRINT"; }   # after a `workstation fetch`
if [ "$REPAIR" = 1 ]; then
    bold "2/6 repairing / upgrading with this machine's enrolment (no code)"
    (cd "$ROOT" && as_user "$FPY" -m foundry_client workstation fetch --out "$UENROLL" --router "$ROUTER" \
        ${FINGERPRINT:+--fingerprint "$FINGERPRINT"} ${WANT_PROJECT:+--project "$WANT_PROJECT"} >/dev/null) \
        || die "could not read this machine's enrolment from the router (revoked? run this again with a New code)"
    pinned
    take_enroll
    ok "enrolment read again: $(py get machine) for $(py get project); router v$(py get router_version)"
else
    bold "2/6 enrolling with the router"
    signed_first
    # v0.181.366: root's own copy of the router's release, before the code is used: without it the
    # machine-wide tools, the Studio slot installer and foundry-workstation could not be installed
    if [ -n "$FIRST_RV" ] && ! root_src "$FIRST_RV"; then
        die "root has no checked copy of v$FIRST_RV (above), which the machine-wide tools come from: stopped before the enrolment, the code is not used, run this again with it later"
    fi
    umask 077
    # FOUNDRY_CLIENT_CONFIG: the workstation user's client.toml (D28 reads whose client it is;
    # this runs as root)
    FOUNDRY_CLIENT_CONFIG="${FOUNDRY_CLIENT_CONFIG:-$HOME_DIR/.config/foundry-client/client.toml}" \
        CODE="$CODE" ROUTER="$ROUTER" FINGERPRINT="$FINGERPRINT" OUT="$ENROLL" rpy "$API" enroll
    umask 022
    # one confirmed just now is pinned from here on (root's record, the Studio slot installer)
    [ -n "$FINGERPRINT" ] || FINGERPRINT="$(py get tls_pinned)"
fi
CODE=""
[ "$REPAIR" = 1 ] || give_enroll
NAME="$(py get machine)"; PROJECT="$(py get project)"; VERSION="$(py get router_version)"
CLONE="$(py get game.clone_url)"; BRANCH="$(py get game.branch)"; STUDIO_SLOT="$(py get studio.slot)"
CLIENTS="$(py get coding_clients)"
GAME="$ROOT/game/$PROJECT"

# phase 8 R5b: the answer's release_sources says where Foundry comes from. With a release key pinned
# (v0.181.365), or when it names more than GitHub, the block reads v$VERSION from every source, checks it, and REPO becomes that folder for
# this run (never kept: the checkout's origin stays ORIGIN). FOUNDRY_REPO given: the list is not used.
ORIGIN="$REPO"
release_source() {
    local rc=0 trusted=no
    [ -z "${FOUNDRY_REPO:-}" ] || return 0
    if [ -n "$(py get tls_pinned)" ] || [ "$(py get tls_trusted)" = True ]; then trusted=yes; fi
    as_user tee "$WORK/release-fetch.py" >/dev/null <<'RELEASE_FETCH'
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
    py sources | (cd "$ROOT" && as_user RELEASE_SIGNERS="$RELEASE_SIGNERS" SIGS_FROM="$SIGS_FROM" SSH_KEYGEN="" \
        python3 "$WORK/release-fetch.py" "$VERSION" "$WORK/release.git" "$trusted") || rc=$?
    case "$rc" in
        0) REPO="$WORK/release.git" ;;
        10) ;;                          # GitHub only and no release key: as without a list
        *) [ "$REPAIR" = 1 ] || warn "the code is used now: make a New code (Access → Machines) to run this again"
           exit 1 ;;
    esac
}
bold "3/6 Foundry v$VERSION, the game, the settings"
UPDATING=""
if [ ! -d "$ROOT/app/.git" ]; then
    release_source
    as_user git -c advice.detachedHead=false clone -q --branch "v$VERSION" -- "$REPO" "$ROOT/app" \
        || die "cannot download Foundry v$VERSION"
    [ "$REPO" = "$ORIGIN" ] || as_user git -C "$ROOT/app" remote set-url origin "$ORIGIN"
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
    release_source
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
# v0.181.366: what root runs below (the machine-wide tools, the Studio slot installer, the
# foundry-workstation command) comes from root's own copy of v$VERSION
HAVE_RSRC=0; if root_src "$VERSION"; then HAVE_RSRC=1; fi
if [ -z "$UPDATING" ]; then
    # v0.181.312: this machine against the router's recommended specs (Fleet → Setup). Below the
    # minimum asks first on a new install, on the terminal (--install-anyway answers yes); a
    # machine already in service (repair, update, another project, a re-enrolment) only warns
    bold "recommended specs"
    SPEC_ARGS=(--enrollment "$UENROLL" --root "$ROOT" --router "$ROUTER")
    [ "$INSTALL_ANYWAY" = 1 ] && SPEC_ARGS+=(--install-anyway)
    [ "$IN_SERVICE" = 1 ] && SPEC_ARGS+=(--warn-only)
    [ "$HAVE_TTY" = 1 ] || SPEC_ARGS+=(--no-ask)
    SRC_RC=0
    (cd "$ROOT" && as_user "$FPY" -m foundry_client workstation spec-check "${SPEC_ARGS[@]}") || SRC_RC=$?
    [ "$SRC_RC" != 3 ] || die "below the recommended minimum. The code is used now: make a New code (Access → Machines) and run it again with --install-anyway to install anyway"
fi
# keys -> the secret store, client.toml, the repo key (values never printed)
SUMMARY=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation apply --enrollment "$UENROLL" --root "$ROOT" \
          --secret-store "$STORE") || die "could not store the keys and settings"
sj() { echo "$SUMMARY" | rpy -c "import json,sys; d=json.load(sys.stdin); print($1)"; }
ok "keys $(sj '"stored" if d["keys_changed"] else "kept"') ($(sj 'd["secret_store"] + " store: " + (", ".join(d["secrets_stored"]) or "nothing new")'))"
ok "projects here: $(sj '", ".join(d["projects"])') (default: $(sj 'd["default_project"]'))"
KEYS_CHANGED=$(sj '1 if d["keys_changed"] else 0')
if [ -n "$UPDATING" ] && [ -n "$(py get tls_pinned)" ] && [ "$(sj '"router_https" in d')" != True ]; then
    case "$(py get release_sources.mode)" in ""|github) ;; *)
        warn "the client here is older than v0.181.363 and cannot keep the router's https address: run this"
        warn "installer once more after it has updated, or Update now never reads the LAN copy" ;;
    esac
fi
REPO_KIND=$(sj 'd["repo"]["kind"]')
REPO_PATH=$(sj 'd["repo"]["path"]')
REPO_WHY=$(sj 'd["repo"].get("problem","")')
[ -z "$REPO_WHY" ] || warn "repo key: $REPO_WHY"
if [ ! -d "$GAME/.git" ]; then
    if [ "$REPAIR" = 1 ] && [ "$REPO_KIND" = none ]; then
        # the game folder is gone: its repo key once more (the router hands it only on request)
        (cd "$ROOT" && as_user "$FPY" -m foundry_client workstation fetch --out "$UENROLL" --router "$ROUTER" \
            ${FINGERPRINT:+--fingerprint "$FINGERPRINT"} --project "$PROJECT" --repo-key >/dev/null) \
            && pinned && take_enroll \
            && SUMMARY=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation apply --enrollment "$UENROLL" \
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
    # v0.181.379: another machine holds the whole history (Fleet names it): this one takes the
    # commits and today's files, and git fetches an old file when it is read
    PART=(); [ "$(py get game.recent_only)" != True ] || PART=(--filter=blob:none)
    [ "$FULL_COPY" = 0 ] || PART=()
    as_user env "${GITENV[@]}" git "${GITC[@]}" clone -q "${PART[@]}" --branch "${BRANCH:-main}" -- "$CLONE" "$GAME" \
        || die "cannot clone $CLONE (a private repo needs workspace.repo_key_secret on the router)"
    if [ -n "$CORE_SSH" ]; then as_user git -C "$GAME" config core.sshCommand "$CORE_SSH"
    elif [ "$REPO_KIND" = ssh ]; then as_user git -C "$GAME" config core.sshCommand "ssh -i $REPO_PATH -o IdentitiesOnly=yes"; fi
    if [ "$REPO_KIND" = https ]; then as_user git -C "$GAME" config credential.helper store; fi
    if [ -n "$PUSH_URL" ]; then as_user git -C "$GAME" config remote.origin.pushurl "$PUSH_URL"; fi
fi
ok "game $PROJECT in $GAME ($(as_user git -C "$GAME" rev-parse --abbrev-ref HEAD))"
PROFILE=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation profile --enrollment "$UENROLL" --root "$ROOT") \
    || die "could not write project.toml / kilo.jsonc"
ok "project.toml and kilo.jsonc ($(echo "$PROFILE" | rpy -c 'import json,sys; w=json.load(sys.stdin)["written"]; print("written: " + ", ".join(w) if w else "kept as they were")'))"
echo "$PROFILE" | rpy -c 'import json,sys; [print("   ! " + p) for p in json.load(sys.stdin).get("problems") or []]'
case " $CLIENTS " in *" opencode "*) ok "coding client: OpenCode (components.opencode on; opencode.jsonc)" ;; esac
if [ "$MOVE" = 1 ]; then
    # the address it had: the apply step above fills the new one in over the client's default
    OLD_AT=$(echo "$CHECK_TXT" | rpy -c 'import json,sys; print(json.load(sys.stdin).get("backend_url",""))' 2>/dev/null || true)
    if MOVED=$(cd "$ROOT" && as_user "$FPY" -m foundry_client workstation move-router --router "$ROUTER" --root "$ROOT" \
            ${OLD_AT:+--old "$OLD_AT"}); then
        KEYS_CHANGED=1                         # a running client starts again with the new address
        ok "this machine uses $ROUTER from now on, and keeps no fingerprint"
        echo "$MOVED" | rpy -c 'import json,sys; [print("   ! " + p + " names another router address: look at it by hand") for p in json.load(sys.stdin)["left"]]'
    else
        warn "this machine still uses its old address: run this installer again with the same options"
    fi
fi
# v0.181.435: what stayed as it was (`use` or `failed`, a tab, the tool), for the last words below
TOOLS_LEFT=""
if [ "$TOOLS" = 1 ]; then
    TOOLS_RC=0
    # the release's install/components.toml: machine-wide steps as root (apt, /usr/local,
    # /opt), then the per-user ones (the game's rokit.toml tools, Studio plugins) as $USER_NAME
    bold "the tools (install/components.toml)"
    if [ "$HAVE_RSRC" = 1 ]; then
        # from / and without the game: the game's own tools are the foundry user's (below), and
        # a folder that user owns gives root no settings (a project's .npmrc, a rokit.toml)
        # (the settings of $USER_NAME say what runs now: root changes no tool in use)
        (FOUNDRY_PROVISION_LEFT="$RWORK/left" FOUNDRY_CLIENT_CONFIG="$HOME_DIR/.config/foundry-client/client.toml" \
            src_py provision --apply --machine-only --components "$COMPONENTS" \
            --enrollment "$ENROLL") \
            || { TOOLS_RC=1; warn "some tools were not installed or changed (the FAIL lines above): the end of this run says what to do"; }
    else
        warn "the machine-wide tools were not installed or checked (root has no copy of v$VERSION): run this installer again with --repair later"
    fi
    (cd "$ROOT" && as_user env FOUNDRY_PROVISION_LEFT="$WORK/left" "$FPY" -m foundry_client provision --apply --user-only --no-elevate \
        --components "$COMPONENTS" --enrollment "$UENROLL" --game "$GAME") \
        || { TOOLS_RC=1; warn "some of $USER_NAME's tools were not installed or changed (the FAIL lines above): the end of this run says what to do"; }
    TOOLS_LEFT=$({ cat "$RWORK/left"; as_user head -c 20000 "$WORK/left"; } 2>/dev/null | tr -d '\000-\010\013-\037' || true)
    [ -n "$TOOLS_LEFT" ] || [ "$TOOLS_RC" = 0 ] || TOOLS_LEFT=$(printf 'failed\tsome tools (the FAIL lines above name them)')
else
    warn "--skip-tools: no tools installed or checked"
fi

bold "4/6 the work from the old workstation"
if [ -n "$IMPORT" ]; then
    as_user tee "$WORK/import.fwx" >/dev/null < "$IMPORT"
    if [ "$HAVE_TTY" = 1 ]; then
        read -r -s -p "The export's passphrase (typing is hidden): " PASS < "$TTY"; echo
    else
        read -r PASS || true
    fi
    printf '%s\n' "$PASS" | as_user "$FPY" -m foundry_client workstation import "$WORK/import.fwx" \
        --root "$ROOT" --passphrase-stdin > "$RWORK/import.json" || die "the import failed"
    PASS=""
    rpy - "$RWORK/import.json" <<'PY'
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
SLOT_DL="curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/v$VERSION/contrib/studio-slot/proxmox/setup-host.sh"
if [ -n "$STUDIO_SLOT" ] && [ "$STUDIO" = 1 ] && [ "$HAVE_RSRC" = 0 ]; then
    warn "the Studio slot installer did not run (root has no copy of v$VERSION): get it with $SLOT_DL and run it with a New code for $STUDIO_SLOT (docs/INSTALL_SLOTS.md)"
elif [ -n "$STUDIO_SLOT" ] && [ "$STUDIO" = 1 ] && [ "$ROUTER_FROM" = user ]; then
    warn "the Studio slot installer did not run: the router address comes from the $USER_NAME user's settings. Run this again with --router, or get it with $SLOT_DL"
elif [ -n "$STUDIO_SLOT" ] && [ "$STUDIO" = 1 ]; then
    SCODE="$(py get studio.code)"
    printf '%s\n' "$SCODE" | FOUNDRY_SETUP_MATCHED=1 bash "$ROOT_SRC/contrib/studio-slot/proxmox/setup-host.sh" \
        --router "$ROUTER" --code-stdin ${FINGERPRINT:+--fingerprint "$FINGERPRINT"} \
        || warn "the Studio slot installer stopped: get it with $SLOT_DL and run it with a New code for $STUDIO_SLOT"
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
rm -f "$ENROLL" "$UENROLL"
if [ "$ROUTER_FROM" = given ] || [ "$ROUTER_FROM" = record ]; then
    if install -d -m 755 -o root -g root "${ROUTER_REC%/*}" \
            && printf 'ROUTER=%s\nFINGERPRINT=%s\n' "${ROUTER//[$'\n\r']/}" "${FINGERPRINT//[$'\n\r']/}" > "$ROUTER_REC.new" \
            && chmod 644 "$ROUTER_REC.new" && mv -f "$ROUTER_REC.new" "$ROUTER_REC"; then
        [ "$ROUTER_FROM" = record ] || ok "root's record of this machine's router: $ROUTER_REC"
    else
        warn "could not write $ROUTER_REC: a repair needs --router"
    fi
else
    warn "root keeps no record of this machine's router (the address came from the $USER_NAME user's settings): run this again with --router once"
fi
if [ "$HAVE_RSRC" = 0 ]; then
    warn "NOT DONE: root had no checked copy of v$VERSION, so the machine-wide tools, the Studio slot installer and foundry-workstation were skipped (above). Run this installer again with --repair"
fi
# v0.181.313: one command for update / repair / status / uninstall from now on. Root runs it,
# so it runs root-owned copies of this release's scripts, never the foundry user's checkout
# (v0.181.366: copied from root's own copy of the release, not from that checkout).
FW_LIB=/usr/local/lib/foundry-workstation
if [ "$HAVE_RSRC" = 0 ]; then
    warn "foundry-workstation not written or updated (root has no copy of v$VERSION)"
elif [ -f "$ROOT_SRC/install/foundry-workstation.sh" ] && case "$ROOT" in *"'"*) false ;; *) true ;; esac; then
    if install -d -m 755 -o root -g root "$FW_LIB" \
        && install -m 644 -o root -g root "$ROOT_SRC/install/foundry-workstation.sh" "$FW_LIB/foundry-workstation.sh" \
        && install -m 644 -o root -g root "$ROOT_SRC/install/workstation.sh" "$FW_LIB/workstation.sh" \
        && printf '#!/bin/sh\n# written by install/workstation.sh (v0.181.313)\nFOUNDRY_WS_ROOT=%s exec bash %s "$@"\n' \
            "'$ROOT'" "$FW_LIB/foundry-workstation.sh" > /usr/local/bin/foundry-workstation.new \
        && chmod 755 /usr/local/bin/foundry-workstation.new \
        && mv -f /usr/local/bin/foundry-workstation.new /usr/local/bin/foundry-workstation; then
        ok "foundry-workstation update | repair | status | uninstall (from now on)"
    else
        warn "could not write /usr/local/bin/foundry-workstation"
    fi
fi
# --- v0.181.435: the tools that stayed as they were, and the way to change them
tools_left() {
    [ -n "$TOOLS_LEFT" ] || return 0
    echo
    printf '\033[1mNot everything is at this release. These tools stayed as they were:\033[0m\n'
    printf '%s\n' "$TOOLS_LEFT" | cut -f2- | sed 's/^/   - /'
    if printf '%s\n' "$TOOLS_LEFT" | grep -q '^use'; then
        echo "   Foundry runs here, and a tool in use is not changed. At a quiet moment stop it, as root:"
        echo "      runuser -u $USER_NAME -- env XDG_RUNTIME_DIR=/run/user/$UID_N systemctl --user stop foundry-client"
        echo "   then run this installer again with --repair. It changes them and starts the service again."
    fi
    if printf '%s\n' "$TOOLS_LEFT" | grep -q '^failed'; then
        echo "   What failed: the FAIL lines above say why. Then run this installer again with --repair."
    fi
}
# --- end
if [ "$START" = 0 ]; then
    tools_left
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
    uctl systemctl --user restart foundry-client.service && ok "the running client restarted with the new settings" \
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

$(printf '\033[1m')$([ -z "$TOOLS_LEFT" ] && echo "Done:" || echo "Done, but not with all tools (see the end):") $NAME is installed for $PROJECT.$(printf '\033[0m')

  Client page   ssh -L $CPORT:127.0.0.1:$CPORT $USER_NAME@${IP:-this-machine}, then http://localhost:$CPORT/
  Status        runuser -l $USER_NAME -c '$FPY -m foundry_client status'
  Active?       Access → Machines → Workstations: if another workstation still runs $PROJECT,
                this one is on standby until you press Make active there.
  Repair        run this installer again and press Enter at the code (no code needed)
  Reinstall     run it with a new code (Access → Machines → New code): fresh keys
EOF
tools_left
