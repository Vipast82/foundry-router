#!/bin/bash
# foundry-workstation: one command for a Linux workstation (Roblox game factory plan 9.2,
# v0.181.313), around install/workstation.sh and the Foundry Client. As root:
#
#   foundry-workstation install    [options]   a new workstation: asks for the router and the
#                                              one-time code (Access → Machines → Add a
#                                              workstation, system Linux)
#   foundry-workstation update     [options]   move to the router's release and its settings,
#                                              keep the tools as they are (no code)
#   foundry-workstation repair     [options]   everything checked again, tools included (no code)
#   foundry-workstation status                 the Foundry Client, its components, the router,
#                                              this machine against the recommended specs, and
#                                              the platform check
#   foundry-workstation uninstall  --keep-state|--delete-state --keep-game|--delete-game [--yes]
#                                              (also: --uninstall)
#
# The options go to install/workstation.sh as they are (--router, --root, --components,
# --install-anyway, ...). The installer links this command as /usr/local/bin/foundry-workstation.
set -euo pipefail

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
INSTALLER="$HERE/workstation.sh"
VERB="${1:-}"
[ $# -gt 0 ] && shift
# The /usr/local/bin command runs root-owned copies in /usr/local/lib/foundry-workstation (never
# the foundry user's own checkout as root) and names the install's root here.
if [ -n "${FOUNDRY_WS_ROOT:-}" ] && ! printf '%s\n' "$@" | grep -qx -- --root; then
    set -- --root "$FOUNDRY_WS_ROOT" "$@"
fi

root_of() {                     # --root DIR among the options, else this file's <root>/app/install
    local prev=""
    for a in "$@"; do
        [ "$prev" = --root ] && { printf '%s' "${a%/}"; return; }
        prev="$a"
    done
    local guess; guess="$(dirname "$(dirname "$HERE")")"
    if [ -x "$guess/venv/bin/python" ]; then printf '%s' "$guess"; else printf '/srv/foundry'; fi
}

case "$VERB" in
    install) exec bash "$INSTALLER" "$@" ;;
    update) exec bash "$INSTALLER" --repair --skip-tools "$@" ;;
    repair) exec bash "$INSTALLER" --repair "$@" ;;
    uninstall|--uninstall) exec bash "$INSTALLER" --uninstall "$@" ;;
    status)
        ROOT="$(root_of "$@")"
        FPY="$ROOT/venv/bin/python"
        [ -x "$FPY" ] || { echo "Foundry is not installed in $ROOT (foundry-workstation install)"; exit 1; }
        USER_NAME=foundry
        run() {                 # as the foundry user (its client, its settings), when root
            if [ "$(id -u)" = 0 ] && id "$USER_NAME" >/dev/null 2>&1; then
                local h; h="$(getent passwd "$USER_NAME" | cut -d: -f6)"
                (cd "$ROOT" && runuser -u "$USER_NAME" -- env HOME="$h" "$@")
            elif [ "$(id -u)" = 0 ]; then
                # v0.181.366: the venv is that user's; root never runs it
                echo "no $USER_NAME user: root does not run $ROOT/venv" >&2; return 1
            else
                (cd "$ROOT" && "$@")
            fi
        }
        rc=0
        run "$FPY" -m foundry_client status || rc=$?
        echo
        drc=0
        run "$FPY" -m foundry_client doctor --platform || drc=$?
        [ "$rc" != 0 ] || rc=$drc
        exit "$rc" ;;
    ""|-h|--help|help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown command '$VERB': install, update, repair, status or uninstall (foundry-workstation help)" >&2; exit 2 ;;
esac
