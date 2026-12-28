#!/bin/bash
# Put the slot's AU checkout (~/work/AnimalUprising) at a commit or branch from its origin (the
# mounted AU checkout) and get Studio onto it:
#   slot-checkout <ref> [--expect-project <id>]   e.g. a sha, master, track/as-d19
#     --expect-project (v0.181.308): refuse (exit 9, "SLOT-GUARD ...") when this slot serves
#     another project (SLOT_PROJECT), so a gate never runs on a slot moved away
# - fetches origin, checks out <ref> detached (the slot never commits);
# - wally install when wally.lock changed (Packages/ is not committed);
# - Rojo live-syncs edits, but Rojo 7.7 misses new files and project-file changes
#   (rojo-rbx/rojo#1300): when the move adds files or touches default.project.json, Rojo is
#   restarted and Studio reopened (Rojo reconnects and syncs on open, no prompt).
#     --sync mcp_push (v0.181.329, plan 11 R1): the project pushes its scripts to Studio itself
#     (studio_sync mcp_push): Rojo is stopped and stays stopped (~/.foundry-sync, read by the
#     entrypoint's Rojo loop), Studio is not reopened, and the OK line ends "(sync mcp_push)".
#     The move that leaves Rojo is still synced by Rojo (Studio then holds the commit's scripts,
#     which the push adopts), and Rojo stops at its end.
#     Without it a slot that pushed before goes back to Rojo (started again, Studio reopened).
#     --tool-sources "<owner/repo ...>" (v0.181.388): the tool sources the owner allows beside the
#     ones this slot has used (see "the tools the game pins" below).
# Prints "SLOT-CHECKOUT <sha> OK" when Studio is ready to be gated.
set -euo pipefail
ref="${1:?usage: slot-checkout <ref>}"
SYNC=rojo
EXPECT=""
TOOLS_OK=""
for ((i = 2; i <= $#; i++)); do
    if [ "${!i}" = "--sync" ]; then j=$((i + 1)); SYNC="${!j:-rojo}"; fi
    if [ "${!i}" = "--expect-project" ]; then j=$((i + 1)); EXPECT="${!j:-}"; fi
    if [ "${!i}" = "--tool-sources" ]; then j=$((i + 1)); TOOLS_OK="${!j:-}"; fi
done
# the owner's allowed tool sources: owner/repo names, commas or blanks between them
TOOLS_OK=$(printf '%s' "$TOOLS_OK" | tr ',' ' ' | tr -cd 'A-Za-z0-9_./ -')
case "$SYNC" in mcp_push|rojo) ;; *) echo "slot-checkout: --sync is mcp_push or rojo"; exit 2 ;; esac
# the game's folder name: AnimalUprising for that project and when none is set (every slot so
# far), else the slot's project id (foundry_coordinator/slots.py game_repo_name)
_p="${SLOT_PROJECT:-${FOUNDRY_PROJECT:-}}"         # v0.181.306: SLOT_PROJECT first
# v0.181.337 (gap audit): a slot with no project set serves animaluprising (the game folder
# below says the same), so an empty SLOT_PROJECT no longer skips the check
_g="${_p:-animaluprising}"
if [ -n "$EXPECT" ] && [ "${_g,,}" != "${EXPECT,,}" ]; then
    echo "SLOT-GUARD this slot serves $_g, not ${EXPECT}: it was moved to another project (Access → Machines)"
    exit 9
fi
case "${_p,,}" in ''|animaluprising) GAME_NAME=AnimalUprising ;; *) GAME_NAME="$_p" ;; esac
FLAG="$HOME/.foundry-sync"
# v0.181.372: a move that began and did not end (wally failed, Studio did not open, the gate was
# stopped). While it is there no move is "already there": the packages are installed again, Rojo
# starts again and Studio reopens
PENDING="$HOME/.foundry-checkout-pending"
TAIL=""; WAS_PUSH=0; TO_PUSH=0
if [ "$SYNC" = mcp_push ]; then
    TAIL=" (sync mcp_push)"
    # leaving Rojo: Rojo syncs this move first (Studio then holds HEAD, which the push adopts),
    # and stops at the end; a slot already pushing has Rojo stopped
    [ "$(cat "$FLAG" 2>/dev/null)" = mcp_push ] || TO_PUSH=1
elif [ -f "$FLAG" ]; then
    WAS_PUSH=1      # back to Rojo: the flag goes after the checkout (Rojo never serves the old tree)
fi
ok() {                                  # ok <sha> <words>: Rojo stops for a pushing project
    if [ "$SYNC" = mcp_push ]; then
        echo mcp_push > "$FLAG"
        pkill -f '[r]ojo serve' 2>/dev/null || true
        sleep 2                         # a Rojo the loop started just before the flag
        pkill -f '[r]ojo serve' 2>/dev/null || true
    fi
    rm -f "$PENDING"
    echo "SLOT-CHECKOUT $1 OK$2$TAIL"
    exit 0
}
AU_SOURCE="${GAME_SOURCE:-${AU_SOURCE:-/work/$GAME_NAME}}"      # GAME_* first, AU_* still read
CO="${GAME_CHECKOUT:-${AU_CHECKOUT:-$HOME/work/$GAME_NAME}}"
export PATH="$HOME/.rokit/bin:$PATH"
# 2026-11-11: a plain clone from the mounted mirror copies the whole history (12 GB for AU);
# slot-3's three copies filled its disk and it went read-only mid gate. The copy borrows the
# mirror's objects (alternates); an older copy is relinked here once. Same function as
# foundry_coordinator/slot_blender.py SHARE_FN.
au_share() {
    co="$1"; src="$2"
    alt="$co/.git/objects/info/alternates"
    [ -s "$alt" ] && return 0
    objs="$(git -C "$src" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)/objects"
    [ -d "$objs" ] || return 0
    head=$(git -C "$co" rev-parse -q --verify HEAD 2>/dev/null || true)
    if [ -n "$head" ] && ! git -C "$src" cat-file -e "$head^{commit}" 2>/dev/null; then
        return 0
    fi
    mkdir -p "$co/.git/objects/info"
    echo "$objs" > "$alt"
    git -C "$co" repack -a -d -l -q && git -C "$co" prune-packed -q
    echo "slot: $co now shares $objs"
}
# a rotated key reaches the slot before the gate (unchanged = one cheap 304); never fails the move
slot-secrets >&2 || true
# a new slot host: its game mirror was empty when the container started, so the first gate
# clones the game here (the mirror now has the track's commit)
first=0
if [ ! -d "$CO/.git" ]; then
    mkdir -p "$(dirname "$CO")"
    git clone -q --no-checkout --shared "$AU_SOURCE" "$CO"
    first=1
fi
# a checkout cut off earlier (disk full or read-only) leaves index.lock: one older than
# 10 min has no git behind it (gates run one at a time on a slot)
find "$CO/.git/index.lock" -mmin +10 -delete 2>/dev/null || true
au_share "$CO" "$AU_SOURCE" || true
cd "$CO"
git fetch -q origin '+refs/heads/*:refs/remotes/origin/*'
target=$(git rev-parse --verify -q "origin/$ref^{commit}" || git rev-parse --verify "$ref^{commit}")
old=$(git rev-parse -q --verify HEAD || true)
again=0; [ ! -f "$PENDING" ] || again=1
# v0.181.388: the tools the game pins. The rokit.toml of the commit asked for is installed
# whenever it differs from what this slot last installed (before: only on a first checkout or
# after an unfinished move, so a slot kept an older lune, selene or stylua when the game moved
# on). A tool from a source (owner/repo) this slot has installed from before, or that the commit
# it stands on names, installs by itself at any version. A tool from a new source waits for the
# owner: the move is refused before anything changes (exit 8, "SLOT-TOOLS ...") until the source
# is given with --tool-sources (the project's slot_tool_sources setting). The file is read
# strictly: comments, the [tools] heading and lines name = "owner/repo@version". A commit that
# changes it into anything else, or brings another tool list rokit reads (aftman.toml,
# foreman.toml), is refused the same way: nothing is installed unseen. A first checkout has
# nothing to compare with and installs what its commit pins.
TOOLS_DONE="$HOME/.foundry-tools-done"
TOOL_SOURCES="$HOME/.foundry-tool-sources"
tool_lines() {                          # every line but comments, blanks and the [tools] heading
    # (bytes, not characters: a line grep could not decode must not hide the lines after it)
    tr -d '\r' | { LC_ALL=C grep -a -v '^[[:space:]]*\(#.*\)\{0,1\}$' || true; } \
        | { LC_ALL=C grep -a -v '^[[:space:]]*\[tools\][[:space:]]*\(#.*\)\{0,1\}$' || true; }
}
tool_sources() {                        # owner/repo of each entry it can read, lower case
    LC_ALL=C sed -n "s/^[[:space:]]*[A-Za-z0-9_-]\{1,\}[[:space:]]*=[[:space:]]*[\"']\([A-Za-z0-9_.-]\{1,\}\/[A-Za-z0-9_.-]\{1,\}\)@[A-Za-z0-9_.+-]\{1,\}[\"'][[:space:]]*\(#.*\)\{0,1\}$/\1/p" \
        | tr 'A-Z' 'a-z'
}
tools_install() {                       # tools_install <1: a failure ends the move | 0: it is a note>
    [ -f rokit.toml ] || return 0
    local want; want=$(git hash-object rokit.toml)
    if rokit install --no-trust-check >/dev/null; then
        echo "$want" > "$TOOLS_DONE"
        { cat "$TOOL_SOURCES" 2>/dev/null || true; tool_lines < rokit.toml | tool_sources; } \
            | sort -u > "$TOOL_SOURCES.new"
        mv -f "$TOOL_SOURCES.new" "$TOOL_SOURCES"
        echo "slot-checkout: the tools rokit.toml pins are installed"
    elif [ "$1" = 1 ]; then
        echo "slot-checkout: rokit could not install the tools rokit.toml pins"
        exit 1
    else
        echo "slot-checkout: note: rokit could not look at the game's tools (rokit.toml did not move)"
    fi
}
tools=0
tools_again() {                         # after the checkout: install when the pinned list moved
    [ -f rokit.toml ] || return 0
    local want have; want=$(git hash-object rokit.toml); have=$(cat "$TOOLS_DONE" 2>/dev/null || true)
    if [ "$again" = 1 ] || { [ "$tools" -gt 0 ] && [ "$want" != "$have" ]; }; then
        tools_install 1                 # (a list just installed, into an emptied home, is not installed twice)
    elif [ "$want" != "$have" ]; then
        # no record yet (a slot from before this release): one look, and a failure is a note
        if [ -n "$have" ]; then tools_install 1; else tools_install 0; fi
    fi
}
# a tool list under a name in another case (Rokit.toml): a disk that does not tell the cases
# apart hands it to rokit as the real one, and the checks below would not see it
if [ "$first" = 0 ] && [ -n "$old" ]; then
    _odd=$(git ls-tree --name-only "$target" \
        | { LC_ALL=C grep -a -i -x -E '(rokit|aftman|foreman)\.toml' || true; } \
        | { LC_ALL=C grep -a -v -x -E '(rokit|aftman|foreman)\.toml' || true; } | tr '\n' ' ')
    if [ -n "${_odd% }" ]; then
        echo "SLOT-TOOLS the commit has ${_odd% }: a tool list's file name is in small letters (rokit.toml)"
        exit 8
    fi
fi
# asked only when a tool list moved between the commit the slot stands on and the one asked for
if [ "$first" = 0 ] && [ -n "$old" ] && \
        ! git diff --quiet "$old" "$target" -- rokit.toml aftman.toml foreman.toml 2>/dev/null; then
    for _other in aftman.toml foreman.toml; do
        if git cat-file -e "$target:$_other" 2>/dev/null; then
            echo "SLOT-TOOLS the commit has $_other, which rokit also installs from and this check does not read"
            exit 8
        fi
    done
fi
if [ "$first" = 0 ] && [ -n "$old" ] && git cat-file -e "$target:rokit.toml" 2>/dev/null && \
        ! git diff --quiet "$old" "$target" -- rokit.toml 2>/dev/null; then
    if [ "$(git show "$target:rokit.toml" | wc -c)" != "$(git show "$target:rokit.toml" | tr -d '\000' | wc -c)" ]; then
        echo "SLOT-TOOLS a line in rokit.toml could not be read: the file holds a NUL byte"
        exit 8
    fi
    _lines=$(git show "$target:rokit.toml" | tool_lines)
    _want=$(printf '%s\n' "$_lines" | tool_sources)
    _n1=$(printf '%s\n' "$_lines" | { LC_ALL=C grep -a -c . || true; })
    _n2=$(printf '%s\n' "$_want" | { LC_ALL=C grep -a -c . || true; })
    if [ "$_n1" != "$_n2" ]; then
        echo "SLOT-TOOLS a line in rokit.toml could not be read: it may hold comments, [tools] and lines name = \"owner/repo@version\""
        exit 8
    fi
    _known=$( { cat "$TOOL_SOURCES" 2>/dev/null || true
                git show "$old:rokit.toml" 2>/dev/null | tool_lines | tool_sources || true
                printf '%s\n' $TOOLS_OK; } | tr 'A-Z' 'a-z' | sort -u)
    _new=$(printf '%s\n' "$_want" | sort -u | { grep -vxF -f <(printf '%s\n' "$_known") || true; } | tr '\n' ' ')
    _new="${_new% }"
    if [ -n "$_new" ]; then
        echo "SLOT-TOOLS new source: $_new"
        exit 8
    fi
fi
echo "$target" > "$PENDING"
if [ "$first" = 1 ] || [ -z "$old" ]; then
    git -c advice.detachedHead=false checkout -q --force "$target"
    echo "slot-checkout: first checkout of the game: installing its toolchain and packages"
    if [ -f rokit.toml ]; then
        rokit self-install >/dev/null 2>&1 || true
        tools_install 1
    fi
    [ -d Packages ] || [ ! -f wally.toml ] || wally install >/dev/null
    if [ "$SYNC" = mcp_push ] && [ "$TO_PUSH" = 0 ]; then
        studio-reopen --wait                # Rojo stays stopped; the gate's push fills Studio
    else
        [ "$WAS_PUSH" = 0 ] || rm -f "$FLAG"
        pkill -f '[r]ojo serve' || true     # entrypoint.sh (re)starts it on the new project
        if [ "$WAS_PUSH" = 1 ]; then sleep 10; else sleep 3; fi   # its loop looks every 5 s
        studio-reopen --wait
        [ "$TO_PUSH" = 0 ] || sleep 10      # Rojo syncs on open before it stops
    fi
    ok "$target" " (first checkout)"
fi
added=$(git diff --name-only --diff-filter=AR "$old" "$target" | wc -l)
proj=$(git diff --name-only "$old" "$target" -- default.project.json | wc -l)
lock=$(git diff --name-only "$old" "$target" -- wally.lock wally.toml | wc -l)
tools=$(git diff --name-only "$old" "$target" -- rokit.toml | wc -l)
if [ "$again" = 1 ]; then
    echo "slot-checkout: the last move did not end: doing all of its steps again"
    added=$((added + 1)); lock=0; [ ! -f wally.toml ] || lock=1
fi
if [ "$WAS_PUSH" = 1 ]; then
    # back to Rojo: Studio reopens so the plugin connects and syncs the checkout
    git -c advice.detachedHead=false checkout -q --force "$target"
    git clean -q -fd -e Packages -e ServerPackages
    tools_again
    [ "$lock" -gt 0 ] && wally install >/dev/null
    echo "slot-checkout: the project serves Rojo again: starting it, reopening Studio"
    rm -f "$FLAG"
    pkill -f '[r]ojo serve' 2>/dev/null || true     # one started meanwhile serves the new tree
    sleep 10                                 # the entrypoint's loop looks every 5 s
    studio-reopen --wait
    ok "$target" " (Rojo again)"
fi
if [ "$old" = "$target" ] && [ "$again" = 0 ]; then
    tools_again
    ok "$target" " (already there)"         # leaving Rojo: it has served this commit
fi
git -c advice.detachedHead=false checkout -q --force "$target"
git clean -q -fd -e Packages -e ServerPackages
tools_again
[ "$lock" -gt 0 ] && wally install >/dev/null
if [ "$SYNC" = mcp_push ] && [ "$TO_PUSH" = 0 ]; then
    # the gate's push writes HEAD's scripts into Studio (studio_gate push): nothing to restart
    [ "$again" = 0 ] || studio-reopen --wait
    ok "$target" ""
fi
if [ "$added" -gt 0 ] || [ "$proj" -gt 0 ]; then
    echo "slot-checkout: $added new file(s), project file changed: $proj -> restarting Rojo + reopening Studio"
    pkill -f '[r]ojo serve' || true          # entrypoint.sh restarts it
    sleep 3
    studio-reopen --wait
    [ "$TO_PUSH" = 0 ] || sleep 10          # Rojo syncs on open before it stops
else
    sleep 3                                   # Rojo pushes the edits to Studio
fi
ok "$target" ""
