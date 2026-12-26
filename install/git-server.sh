#!/usr/bin/env bash
# Foundry's LAN git server: Forgejo in its own Debian 13 LXC (Roblox game factory plan 12.3,
# D32, D33). One instance for every user; LAN only (it listens on its LAN address, registration
# closed, HTTPS with its own certificate whose fingerprint the router pins, git over ssh on a fixed
# port).
#
#   git-server.sh install [--router https://<router>:<https port>] [--fingerprint <SHA-256>]
#                         [--code-stdin] [--admin <name>] [--http-port 3000] [--ssh-port 2222]
#                         [--backup-dir <NAS folder>] [--forgejo-version <X.Y.Z>]
#                         [--mirror-domains github.com,*.github.com,...]
#       Installs Forgejo, makes the admin user (its first password is shown once), enrols with a
#       code from the router's Access → Git servers, and sets up the nightly backup and the
#       status report. Run it again to repair or to enrol again with a new code.
#       Without --fingerprint (and with none stored) the router's certificate must be one this
#       machine trusts by itself, as a DNS name with a public certificate has; else it asks.
#       --fingerprint none forgets the stored one.
#   git-server.sh update [--forgejo-version <X.Y.Z>]
#       A backup first, then the newest Forgejo release (or the version given), and this
#       script from the router's release. From v0.181.359 it also raises Forgejo's [attachment]
#       MAX_SIZE when the router's release has larger files (that key only; Forgejo restarts
#       only when it changed).
#   git-server.sh backup
#       forgejo dump to the NAS folder, copied in one step (<file>.part, then renamed), keeping
#       14 daily and 8 weekly copies. Run every night by foundry-git-backup.timer.
#   git-server.sh restore --from <dump.zip> --yes-replace-everything
#       Stops Forgejo, moves today's data aside (never deleted) and puts the dump's back.
#   git-server.sh status
#       What runs, the address, the last backup and the router.
#   git-server.sh report
#       Sends the status to the router. Run every 5 minutes by foundry-git-report.timer.
#
# Exit codes: 0 done, 1 failed, 2 bad arguments. Nothing here prints the admin token or the
# router's report token.
set -euo pipefail

VERSION="0.181.405"                          # this script's Foundry release
STATE=/etc/foundry-git                       # git.env (settings), router.env (0600)
WORK=/var/lib/forgejo                        # Forgejo's WORK_PATH
CONF=/etc/forgejo/app.ini
BIN=/usr/local/bin/forgejo
RUNDIR=/var/lib/foundry-git                  # backup.json, local dumps
GIT_USER=git
KEEP_DAILY=14
KEEP_WEEKLY=8

say()  { printf '%s\n' "$*"; }
ok()   { printf '   \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '   \033[33m!\033[0m %s\n' "$*" >&2; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
bad()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 2; }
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
usage() { sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'; }

envget() { [ -f "$1" ] && sed -n "s/^$2=//p" "$1" | tail -1 || true; }
envset() {                                   # envset <file> <KEY> <value>
    local f="$1" k="$2" v="$3" t
    t=$(mktemp "$f.XXXXXX")
    { [ -f "$f" ] && grep -v "^$k=" "$f" || true; printf '%s=%s\n' "$k" "$v"; } > "$t"
    chmod 600 "$t"; mv -f "$t" "$f"
}

CMD="${1:-}"; [ $# -gt 0 ] && shift || true
ROUTER=""; FINGERPRINT=""; CODE_STDIN=0; ADMIN=""; HTTP_PORT=""; SSH_PORT=""; BACKUP_DIR=""
FJ_VERSION=""; FROM=""; YES=0; MIRROR_DOMAINS=""
val() { [ $# -ge 2 ] && [ -n "$2" ] || bad "$1 needs a value"; }
while [ $# -gt 0 ]; do
    case "$1" in
        --router) val "$@"; ROUTER="$2"; shift 2 ;;
        --fingerprint) val "$@"; FINGERPRINT="$2"; shift 2 ;;
        --code-stdin) CODE_STDIN=1; shift ;;
        --admin) val "$@"; ADMIN="$2"; shift 2 ;;
        --http-port) val "$@"; HTTP_PORT="$2"; shift 2 ;;
        --ssh-port) val "$@"; SSH_PORT="$2"; shift 2 ;;
        --backup-dir) val "$@"; BACKUP_DIR="$2"; shift 2 ;;
        --mirror-domains) val "$@"; MIRROR_DOMAINS="$2"; shift 2 ;;
        --forgejo-version) val "$@"; FJ_VERSION="$2"; shift 2 ;;
        --from) val "$@"; FROM="$2"; shift 2 ;;
        --yes-replace-everything) YES=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) bad "unknown option $1 (git-server.sh --help)" ;;
    esac
done
case "$CMD" in install|update|backup|restore|status|report) ;;
    ""|-h|--help|help) usage; exit 0 ;;
    *) bad "unknown command $CMD: install, update, backup, restore, status or report" ;;
esac
for p in "$HTTP_PORT" "$SSH_PORT"; do
    [ -z "$p" ] && continue
    [[ "$p" =~ ^[0-9]{1,5}$ ]] && [ "$p" -ge 1 ] && [ "$p" -le 65535 ] || bad "ports: 1-65535"
done
case "$FJ_VERSION" in ''|[0-9]*.[0-9]*.[0-9]*) ;; *) bad "--forgejo-version: X.Y.Z" ;; esac
# where mirrors may push to or pull from (Forgejo's [migrations] ALLOWED_DOMAINS; v0.181.333):
# public host names only, the same list as the router's Access → Git servers → Mirror hosts
# each entry: [*.]name.tld, a public name (the last label letters only: never an IP address),
# never a LAN or wildcard-DNS name; the same rule as the router's Mirror hosts
md_ok() {
    local d n=0 parts=()
    [ -n "$1" ] || return 1
    case "$1" in *,,*|,*|*,) return 1 ;; esac
    IFS=, read -ra parts <<< "$1"          # no glob expansion of *.name
    for d in "${parts[@]}"; do
        n=$((n + 1)); [ "$n" -le 30 ] || return 1
        [[ "$d" =~ ^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]] || return 1
        case ".${d#\*.}" in
            *.lan|*.local|*.localhost|*.internal|*.home.arpa|*.nip.io|*.sslip.io|*.xip.io|\
            *.localtest.me|*.lvh.me|*.traefik.me|*.localdomain|*.home|*.corp|*.test) return 1 ;;
        esac
        # v0.181.339: never a public suffix itself (co.uk, github.io): anyone has names below it
        case "${d#\*.}" in
            github.io|gitlab.io|codeberg.page|pages.dev|workers.dev|netlify.app|vercel.app|\
            herokuapp.com|fly.dev|onrender.com|web.app|firebaseapp.com|appspot.com|blogspot.com|\
            azurewebsites.net|cloudfront.net|amazonaws.com|s3.amazonaws.com|duckdns.org|ngrok.io|\
            ngrok-free.app|trycloudflare.com|repl.co|glitch.me|surge.sh|now.sh|dyndns.org|\
            no-ip.org|ddns.net) return 1 ;;
        esac
        [[ "${d#\*.}" =~ ^(co|com|net|org|gov|edu|ac|or|ne|go|gob|mil|nic|ltd|plc|sch|nhs|police|biz|info|nom|gen|firm)\.[a-z]{2}$ ]] && return 1
    done
    return 0
}
[ -z "$MIRROR_DOMAINS" ] || md_ok "$MIRROR_DOMAINS" \
    || bad "--mirror-domains: public host names separated by commas, no spaces (e.g. github.com,*.github.com)"
DEFAULT_MIRROR_DOMAINS="github.com,*.github.com,codeberg.org,*.codeberg.org,gitlab.com,*.gitlab.com"
case "$ADMIN" in ''|[A-Za-z0-9]*) ;; *) bad "--admin: a user name" ;; esac
[[ -z "$ADMIN" || "$ADMIN" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$ ]] || bad "--admin: letters, digits, _ . -"

need_root() { [ "$(id -u)" = 0 ] || die "run this as root inside the git server's LXC"; }
as_git() { runuser -u "$GIT_USER" -- "$@"; }
fj() { as_git "$BIN" --config "$CONF" --work-path "$WORK" "$@"; }

# ---------------------------------------------------------------- the router helper (python3)
# One small helper for every call to the router: the certificate pinned (given, or shown and
# confirmed once), or with none pinned checked the normal way (chain, name, dates); the code and
# tokens passed on stdin or in a 0600 file, never on the command line.
API="$RUNDIR/router-api.py"
write_api() {
    mkdir -p "$RUNDIR"; chmod 700 "$RUNDIR"
    cat > "$API" <<'PY'
import hashlib, http.client, json, os, socket, ssl, sys, urllib.parse

def conn(router, fp):
    u = urllib.parse.urlsplit(router)
    if u.scheme != "https":
        sys.exit("✗ the router's address must be its HTTPS one (https://<router>:<https port>)")
    ctx = ssl.create_default_context()
    if not fp:
        c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
        try:
            c.connect()
        except ssl.SSLCertVerificationError as e:
            sys.exit(f"✗ the router's certificate is not trusted here ({e.verify_message or e}), and "
                     "none is pinned: stopped")
        return c, ""
    ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=30, context=ctx)
    c.connect()
    got = hashlib.sha256(c.sock.getpeercert(binary_form=True)).hexdigest().upper()
    if fp.replace(":", "").upper() != got:
        c.close()
        sys.exit("✗ the router's certificate is not the one pinned: stopped. (For your DNS name with a "
                 "trusted certificate: git-server.sh install --fingerprint none forgets it)")
    return c, got

def call(c, method, path, body=None, token=""):
    h = {"Content-Type": "application/json", "User-Agent": "foundry-git-server/1"}
    if token:
        h["Authorization"] = "Bearer " + token
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    raw = r.read()
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    return r.status, data

def http_said(status):
    # nothing here follows a redirect
    return (f"HTTP {status}, a redirect and not the router's own answer. Does your reverse proxy ask for "
            "its own sign-in? It must leave out the paths that machines use (docs/INSTALL_ROUTER.md, "
            "section 6)" if 300 <= status < 400 else f"HTTP {status}")

def why(status, data):
    e = data.get("error") or {}
    return (e.get("message") if isinstance(e, dict) else str(e)) or http_said(status)

def save(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)

cmd = sys.argv[1]
if cmd == "enroll":
    # stdin: line 1 the code, line 2 the admin token (never printed, never on disk)
    code = sys.stdin.readline().strip()
    token = sys.stdin.readline().strip()
    env = os.environ
    body = {"code": code, "hostname": socket.gethostname(), "url": env["FJ_URL"],
            "ssh_port": int(env["FJ_SSH_PORT"]), "host_keys": [open(env["FJ_HOST_KEY"]).read().strip()],
            "tls_fingerprint": env["FJ_FP"], "admin_user": env["FJ_ADMIN"], "admin_token": token,
            "forgejo_version": env.get("FJ_VERSION", ""), "foundry_version": env.get("FOUNDRY_VERSION", "")}
    try:
        c, fp = conn(env["ROUTER"], env.get("FINGERPRINT", ""))
        st, data = call(c, "POST", "/v1/foundry/git-server/enroll", body)
    except OSError as e:
        sys.exit(f"✗ cannot reach the router at {env['ROUTER']} ({e})")
    token = body["admin_token"] = None
    if st != 200:
        sys.exit(f"✗ the router refused the enrolment: {why(st, data)}")
    save(env["OUT"], "\n".join([f"FOUNDRY_URL={env['ROUTER']}", f"FOUNDRY_TLS_FINGERPRINT={fp}",
                                f"FOUNDRY_GIT_SERVER={data['server']}",
                                f"FOUNDRY_REPORT_TOKEN={data['report_token']}"]) + "\n")
    print(f"   ✓ enrolled as {data['server']} (router v{data.get('router_version', '?')})")
elif cmd == "report":
    env = os.environ
    vals = {}
    for line in open(env["OUT"]):
        k, _, v = line.strip().partition("=")
        vals[k] = v
    body = json.loads(sys.stdin.read() or "{}")
    try:
        c, _ = conn(vals["FOUNDRY_URL"], vals.get("FOUNDRY_TLS_FINGERPRINT") or "")
        st, data = call(c, "POST", "/v1/foundry/git-server/status", body,
                        token=vals["FOUNDRY_REPORT_TOKEN"])
    except (OSError, KeyError) as e:
        sys.exit(f"cannot reach the router ({e})")
    if st != 200:
        sys.exit(f"the router refused the report: {why(st, data)}")
    if isinstance(data, dict) and data.get("backup_now") is True:
        # v0.181.336: the last backup failed; the router asks for one more try now
        import subprocess
        subprocess.run(["systemctl", "start", "--no-block", "foundry-git-backup.service"],
                       check=False)
        print("the router asked for a new backup: started")
elif cmd == "version":                       # the router's version, its certificate checked
    vals = {}
    for line in open(os.environ["OUT"]):
        k, _, v = line.strip().partition("=")
        vals[k] = v
    c, _ = conn(vals["FOUNDRY_URL"], vals.get("FOUNDRY_TLS_FINGERPRINT") or "")
    st, data = call(c, "GET", "/health")
    print(str(data.get("version") or "") if st == 200 else "")
elif cmd == "fingerprint":                   # fingerprint <pem>: SHA-256 of its DER
    import base64
    pem = open(sys.argv[2]).read()
    b64 = "".join(l for l in pem.splitlines() if l and not l.startswith("-----"))
    print(hashlib.sha256(base64.b64decode(b64)).hexdigest().upper())
PY
}

# ---------------------------------------------------------------- Forgejo downloads
fj_latest() {
    curl -fsSL -m 30 "https://codeberg.org/api/v1/repos/forgejo/forgejo/releases/latest" \
        | python3 -c 'import json,sys; t=json.load(sys.stdin).get("tag_name",""); print(t[1:] if t.startswith("v") else t)'
}
arch() {
    case "$(uname -m)" in x86_64) echo amd64 ;; aarch64|arm64) echo arm64 ;;
        *) die "this machine's CPU ($(uname -m)) has no Forgejo build here" ;; esac
}
fetch_forgejo() {                            # fetch_forgejo <version> -> $BIN.new (checked)
    local v="$1" a url tmp want got
    a=$(arch)
    url="https://codeberg.org/forgejo/forgejo/releases/download/v$v/forgejo-$v-linux-$a"
    tmp=$(mktemp -d)
    curl -fsSLo "$tmp/forgejo" "$url" || { rm -rf "$tmp"; die "cannot download Forgejo $v ($url)"; }
    want="${FOUNDRY_FORGEJO_SHA256:-}"
    if [ -z "$want" ]; then
        want=$(curl -fsSL -m 30 "$url.sha256" | awk '{print $1; exit}') \
            || { rm -rf "$tmp"; die "cannot read Forgejo $v's SHA-256 ($url.sha256)"; }
    fi
    got=$(sha256sum "$tmp/forgejo" | cut -d' ' -f1)
    [ -n "$want" ] && [ "${got,,}" = "${want,,}" ] \
        || { rm -rf "$tmp"; die "Forgejo $v's download has SHA-256 $got, not the published $want: stopped, nothing changed"; }
    install -m 0755 "$tmp/forgejo" "$BIN.new"
    rm -rf "$tmp"
    ok "Forgejo $v downloaded (SHA-256 checked)"
}

fj_installed() {                             # the installed Forgejo's version ("" when none)
    [ -x "$BIN" ] || return 0
    "$BIN" --version 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "version") {split($(i + 1), a, "+"); print a[1]; exit}}'
}

# is the router's certificate one this machine trusts by itself (chain, name, dates)? Else why not,
# in $TLS_WHY. Sends nothing but a GET /health (-q: no option from a ~/.curlrc)
TLS_WHY=""
router_trusted() { TLS_WHY=$(curl -q -sS -m 15 -o /dev/null "$1/health" 2>&1) && return 0; TLS_WHY="${TLS_WHY%%$'\n'*}"; return 1; }
router_fp() {                                # router_fp <https://host[:port]>: its certificate's SHA-256
    local hp="${1#https://}"; hp="${hp%%/*}"
    case "$hp" in *:*) ;; *) hp="$hp:443" ;; esac
    echo | openssl s_client -connect "$hp" 2>/dev/null | openssl x509 -noout -fingerprint -sha256 2>/dev/null \
        | cut -d= -f2 | tr -d ':' | tr '[:lower:]' '[:upper:]'
}

lan_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") {print $(i + 1); exit}}'; }

wait_up() {                                  # wait_up <url>
    local _
    for _ in $(seq 1 60); do
        # /api/healthz answers without a sign-in (REQUIRE_SIGNIN_VIEW covers /api/v1)
        curl -fsk -m 5 "$1/api/healthz" >/dev/null 2>&1 && return 0
        sleep 2
    done
    return 1
}

# ---------------------------------------------------------------- backup
prune() {                                    # prune <dir> <host>: 14 daily + 8 weekly (Sundays)
    local dir="$1" host="$2" f day n=0 w=0
    # newest first; only this server's own names: forgejo-dump-<host>-YYYY-MM-DD.zip
    while IFS= read -r f; do
        day="${f: -14:10}"
        if [ "$n" -lt "$KEEP_DAILY" ]; then n=$((n + 1)); continue; fi
        if [ "$w" -lt "$KEEP_WEEKLY" ] && [ "$(date -d "$day" +%u 2>/dev/null || echo 0)" = 7 ]; then
            w=$((w + 1)); continue
        fi
        rm -f -- "$f"
    done < <(find "$dir" -maxdepth 1 -name "forgejo-dump-$host-????-??-??.zip" -type f | sort -r)
    PRUNE_DAILY=$n; PRUNE_WEEKLY=$w
}
copy_one_step() {                            # copy_one_step <src> <dest file>
    # the training archive's lesson (Samba refuses to replace on some datasets): write a .part,
    # rename it over the target, and when that is refused, remove the target and rename again
    local src="$1" dst="$2"
    cp -f -- "$src" "$dst.part" || { rm -f -- "$dst.part"; return 1; }
    [ "$(stat -c %s -- "$dst.part")" = "$(stat -c %s -- "$src")" ] || { rm -f -- "$dst.part"; return 1; }
    mv -f -- "$dst.part" "$dst" 2>/dev/null && return 0
    # some NAS shares refuse to rename over a file: keep the old copy aside until the new one is in
    mv -f -- "$dst" "$dst.old" 2>/dev/null || true
    if mv -f -- "$dst.part" "$dst"; then rm -f -- "$dst.old"; return 0; fi
    mv -f -- "$dst.old" "$dst" 2>/dev/null || true
    rm -f -- "$dst.part"
    return 1
}
write_backup_state() {                       # write_backup_state <ok true|false> <detail> <dest> <size_mb>
    mkdir -p "$RUNDIR"
    python3 - "$RUNDIR/backup.json" "$@" "${PRUNE_DAILY:-0}" "${PRUNE_WEEKLY:-0}" <<'PY'
import json, os, sys, time
path, ok, detail, dest, size, daily, weekly = sys.argv[1:8]
d = {"ok": ok == "true", "detail": detail[:300], "dest": dest[:300], "daily": int(daily),
     "weekly": int(weekly)}
try:
    d["size_mb"] = round(float(size), 1)
except ValueError:
    pass
old = {}
try:
    old = json.load(open(path))
except (OSError, ValueError):
    pass
d["last_ts"] = time.time() if d["ok"] else old.get("last_ts")
d["tried_ts"] = time.time()
tmp = path + ".tmp"
json.dump(d, open(tmp, "w"))
os.replace(tmp, path)
PY
}
do_backup() {
    need_root
    local dir day host name tmp out stage size
    dir="$(envget "$STATE/git.env" BACKUP_DIR)"
    day=$(date +%F)
    host=$(hostname -s 2>/dev/null | tr -cd 'A-Za-z0-9-' || true); host="${host:-forgejo}"
    name="forgejo-dump-$host-$day.zip"     # the host in the name: two servers may share a folder
    stage="$RUNDIR/backup-stage"
    rm -rf "$stage"; mkdir -p "$RUNDIR"; (umask 077; mkdir "$stage")   # 700, made so
    tmp=$(mktemp -d "$WORK/dump.XXXXXX"); chown "$GIT_USER:$GIT_USER" "$tmp"
    out="$tmp/$name"
    fail_backup() {                          # fail_backup <why> <dest> [size]
        write_backup_state false "$1" "$2" "${3:-0}"
        rm -rf "$tmp" "$stage"; die "$1"
    }
    if ! (cd "$tmp" && fj dump --type zip --file "$out" >/dev/null 2>"$stage/err"); then
        fail_backup "forgejo dump failed: $(tail -c 200 "$stage/err" | tr '\n' ' ')" "${dir:-local}"
    fi
    # out of the folder the git user owns before root reads it; a link is never followed
    mv -f -- "$out" "$stage/$name" 2>/dev/null || fail_backup "forgejo dump wrote no file" "${dir:-local}"
    rm -rf "$tmp"
    [ -f "$stage/$name" ] && [ ! -L "$stage/$name" ] || fail_backup "the dump is not a plain file" "${dir:-local}"
    size=$(du -m "$stage/$name" | cut -f1)
    if [ -n "$dir" ]; then
        if [ ! -d "$dir" ] || ! touch "$dir/.foundry-write-test" 2>/dev/null; then
            fail_backup "the NAS folder $dir is not there or not writable (is it mounted?)" "$dir" "$size"
        fi
        rm -f "$dir/.foundry-write-test"
        copy_one_step "$stage/$name" "$dir/$name" || fail_backup "the copy to $dir failed" "$dir" "$size"
        prune "$dir" "$host"
        write_backup_state true "forgejo dump of $day" "$dir" "$size"
    else
        mkdir -p "$RUNDIR/dumps"; chmod 700 "$RUNDIR/dumps"
        copy_one_step "$stage/$name" "$RUNDIR/dumps/$name" \
            || fail_backup "the copy to $RUNDIR/dumps failed (disk full?)" local "$size"
        prune "$RUNDIR/dumps" "$host"
        write_backup_state true "forgejo dump of $day (on this server only: set a NAS folder)" local "$size"
    fi
    rm -rf "$stage"
    ok "backup of $day (${size} MB) to ${dir:-$RUNDIR/dumps}"
}

# ---------------------------------------------------------------- report and status
status_json() {
    local fv disk free repos up
    fv=$(fj_installed || true)
    disk=$(df --output=pcent "$WORK" 2>/dev/null | tail -1 | tr -dc '0-9')
    free=$(df -BG --output=avail "$WORK" 2>/dev/null | tail -1 | tr -dc '0-9')
    repos=$(find "$WORK/data/forgejo-repositories" -mindepth 2 -maxdepth 2 -name '*.git' -type d 2>/dev/null | wc -l)
    up=$(awk '{print int($1)}' /proc/uptime 2>/dev/null || echo 0)
    python3 - "$RUNDIR/backup.json" "$VERSION" "${fv:-}" "${disk:-}" "${free:-}" "${repos:-0}" "$up" <<'PY'
import json, sys
path, foundry, fj, disk, free, repos, up = sys.argv[1:8]
out = {"foundry": foundry, "forgejo": fj, "repos": int(repos or 0), "uptime_s": int(up or 0)}
if disk:
    out["disk_pct"] = int(disk)
if free:
    out["disk_free_gb"] = int(free)
try:
    out["backup"] = json.load(open(path))     # v0.181.336: tried_ts too (the retry reads it)
except (OSError, ValueError):
    pass
print(json.dumps(out))
PY
}
do_report() {
    [ -f "$STATE/router.env" ] || { say "not enrolled: nothing to report"; exit 0; }
    write_api
    status_json | OUT="$STATE/router.env" python3 "$API" report
}
do_status() {
    local url
    url="$(envget "$STATE/git.env" FJ_URL)"
    say "Foundry git server (installer v$VERSION)"
    say "  Forgejo:   $("$BIN" --version 2>/dev/null | head -1 || echo 'not installed')"
    say "  service:   $(systemctl is-active forgejo 2>/dev/null || echo unknown)"
    say "  address:   ${url:-?}  (ssh port $(envget "$STATE/git.env" FJ_SSH_PORT))"
    say "  backups:   $(envget "$STATE/git.env" BACKUP_DIR || true)"
    [ -f "$RUNDIR/backup.json" ] && say "  last:      $(cat "$RUNDIR/backup.json")"
    if [ -f "$STATE/router.env" ]; then
        say "  router:    $(envget "$STATE/router.env" FOUNDRY_URL) as $(envget "$STATE/router.env" FOUNDRY_GIT_SERVER)"
    else
        say "  router:    not enrolled"
    fi
}

# ---------------------------------------------------------------- restore
RESTORE_TMP=""; RESTORE_ASIDE=""; RESTORE_DONE=0
restore_undo() {                             # a failed restore puts today's data back and restarts
    [ "$RESTORE_DONE" = 1 ] && return 0
    if [ -n "$RESTORE_ASIDE" ] && [ -d "$RESTORE_ASIDE" ]; then
        warn "the restore failed: putting today's data back"
        rm -rf "$WORK"; mv "$RESTORE_ASIDE" "$WORK"
        [ -f "$RESTORE_ASIDE.app.ini" ] && cp -a "$RESTORE_ASIDE.app.ini" "$CONF"
    fi
    [ -n "$RESTORE_TMP" ] && rm -rf "$RESTORE_TMP"
    systemctl start forgejo 2>/dev/null || true
    systemctl start foundry-git-backup.timer foundry-git-report.timer 2>/dev/null || true
}
do_restore() {
    need_root
    [ -n "$FROM" ] && [ -f "$FROM" ] || bad "restore --from <forgejo-dump-....zip> (a file)"
    [ "$YES" = 1 ] || bad "restore replaces every repo and the database: add --yes-replace-everything"
    local tmp aside sql k v
    mkdir -p "$RUNDIR"; chmod 700 "$RUNDIR"
    tmp=$(mktemp -d "$RUNDIR/restore.XXXXXX"); RESTORE_TMP="$tmp"
    trap restore_undo EXIT
    command -v unzip >/dev/null || apt-get install -y -qq unzip >/dev/null
    unzip -q "$FROM" -d "$tmp" || die "cannot read $FROM"
    sql=$(ls "$tmp"/forgejo-db.sql "$tmp"/gitea-db.sql 2>/dev/null | head -1 || true)
    [ -n "$sql" ] || die "$FROM holds no database dump"
    [ -d "$tmp/data" ] || [ -d "$tmp/repos" ] || die "$FROM holds no data or repos"
    systemctl stop foundry-git-backup.timer foundry-git-report.timer 2>/dev/null || true
    systemctl stop forgejo
    aside="$WORK.before-restore-$(date +%Y%m%d-%H%M%S)"
    cp -a "$CONF" "$aside.app.ini"
    mv "$WORK" "$aside"; RESTORE_ASIDE="$aside"        # moved, not copied: no third copy on disk
    mkdir -p "$WORK/custom" "$WORK/log"
    if [ -d "$tmp/data" ]; then cp -a "$tmp/data" "$WORK/data"; else mkdir -p "$WORK/data"; fi
    if [ -d "$tmp/repos" ]; then
        rm -rf "$WORK/data/forgejo-repositories"
        cp -a "$tmp/repos" "$WORK/data/forgejo-repositories"
    fi
    if [ ! -f "$WORK/data/ssh/foundry_ed25519" ] && [ -f "$aside/data/ssh/foundry_ed25519" ]; then
        mkdir -p "$WORK/data/ssh"; cp -a "$aside/data/ssh/foundry_ed25519" "$aside/data/ssh/foundry_ed25519.pub" "$WORK/data/ssh/"
    fi
    rm -f "$WORK/data/forgejo.db"
    sqlite3 "$WORK/data/forgejo.db" < "$sql"
    if [ -f "$tmp/app.ini" ]; then
        # the dump's keys: 2FA secrets and mirror credentials are encrypted with SECRET_KEY
        for k in SECRET_KEY INTERNAL_TOKEN JWT_SECRET LFS_JWT_SECRET; do
            v=$(sed -n "s/^$k *= *//p" "$tmp/app.ini" | head -1)
            [ -n "$v" ] || continue
            [[ "$v" =~ ^[A-Za-z0-9._~+/=-]+$ ]] || { warn "the dump's $k looks odd: kept this server's"; continue; }
            sed -i "s|^$k *= *.*|$k = $v|" "$CONF"
        done
        ok "the dump's keys are in app.ini (this server's address, ports and certificate stay)"
    else
        warn "the dump has no app.ini: 2FA and mirror passwords made before it cannot be read with this server's keys"
    fi
    chown -R "$GIT_USER:$GIT_USER" "$WORK"; chmod 750 "$WORK"
    systemctl start forgejo
    wait_up "$(envget "$STATE/git.env" FJ_URL)" || die "Forgejo did not come back after the restore"
    RESTORE_DONE=1
    trap - EXIT
    rm -rf "$tmp"
    fj admin regenerate hooks >/dev/null 2>&1 || true
    systemctl start foundry-git-backup.timer foundry-git-report.timer 2>/dev/null || true
    ok "restored from $FROM; today's data is kept at $aside (delete it yourself once the restore is checked)"
    say "   On a new LXC the certificate is new: the router's pin no longer matches. Make a new code on"
    say "   Access → Git servers and run git-server.sh install again (Forgejo and the restored repos stay)."
}

# ---------------------------------------------------------------- install
write_unit_files() {
    cat > /etc/systemd/system/forgejo.service <<EOF
[Unit]
Description=Forgejo (Foundry's LAN git server)
After=network-online.target
Wants=network-online.target

[Service]
User=$GIT_USER
Group=$GIT_USER
WorkingDirectory=$WORK
ExecStart=$BIN web --config $CONF --work-path $WORK
Restart=always
RestartSec=5
Environment=USER=$GIT_USER HOME=$WORK
AmbientCapabilities=CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
EOF
    if [ -f "$0" ] && head -c 300 "$0" | grep -q "Foundry's LAN git server"; then
        [ "$(readlink -f "$0")" = /usr/local/sbin/git-server.sh ] || install -m 0755 "$0" /usr/local/sbin/git-server.sh
    else
        die "run this script from its file (bash git-server.sh install), not from a pipe"
    fi
    cat > /etc/systemd/system/foundry-git-backup.service <<'EOF'
[Unit]
Description=Foundry git server: nightly forgejo dump to the NAS folder
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/git-server.sh backup
ExecStartPost=-/usr/local/sbin/git-server.sh report
EOF
    cat > /etc/systemd/system/foundry-git-backup.timer <<'EOF'
[Unit]
Description=Foundry git server: nightly backup
[Timer]
OnCalendar=*-*-* 03:15:00
RandomizedDelaySec=900
Persistent=true
[Install]
WantedBy=timers.target
EOF
    cat > /etc/systemd/system/foundry-git-report.service <<'EOF'
[Unit]
Description=Foundry git server: status to the router
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/git-server.sh report
EOF
    cat > /etc/systemd/system/foundry-git-report.timer <<'EOF'
[Unit]
Description=Foundry git server: status every 5 minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
}
# ---- Forgejo's attachment limit (v0.181.359, phase 8 R3): the router copies each release's
# files (the Foundry Client's installers) to this server as release assets, which Forgejo's
# [attachment] MAX_SIZE (MB, default 2048) limits. [repository.upload] is for files uploaded into
# a repository in the web UI, not release assets, and Forgejo serves HTTPS itself (no proxy).
ATTACH_DEFAULT_MB=2048
attach_need() {                              # attach_need <release>: "<MB needed> <largest asset MB>"
    # the largest asset of that GitHub release, twice over, in steps of 256 MB, never below
    # Forgejo's default; an unreadable release needs the default
    local rel="$1" big=""
    if [[ "$rel" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]; then
        big=$(curl -fsSL -m 20 --max-filesize 1048576 -H 'Accept: application/vnd.github+json' \
                "https://api.github.com/repos/Vipast82/foundry-router/releases/tags/v$rel" 2>/dev/null \
              | python3 -c '
import json, sys
try:
    a = json.load(sys.stdin).get("assets") or []
    print(max([int(x.get("size") or 0) for x in a if isinstance(x, dict)] or [0]))
except Exception:
    print(0)' 2>/dev/null || true)
    fi
    [[ "$big" =~ ^[0-9]{1,15}$ ]] || big=0
    local mb=$(( (big * 2 + 1048575) / 1048576 ))
    mb=$(( (mb + 255) / 256 * 256 ))
    [ "$mb" -ge "$ATTACH_DEFAULT_MB" ] || mb=$ATTACH_DEFAULT_MB
    printf '%s %s\n' "$mb" "$(( (big + 1048575) / 1048576 ))"
}
attach_current() {                           # attach_current [<app.ini>]: [attachment] MAX_SIZE as written ('' when none)
    local f="${1:-$CONF}"
    [ -f "$f" ] || return 0
    awk -v q="'" '/^[[:space:]]*\[/ { s = ($0 ~ /^[[:space:]]*\[attachment\][[:space:]]*$/) }
         s && /^[[:space:]]*MAX_SIZE[[:space:]]*=/ { sub(/^[^=]*=[[:space:]]*/, ""); sub(/[;#].*$/, "")
                                                    sub(/[[:space:]]+$/, ""); gsub("^[\"`" q "]|[\"`" q "]$", "")
                                                    print; exit }' "$f"
}
set_attach_max() {                           # set_attach_max <MB>: [attachment] MAX_SIZE only, in place
    # every other line stays byte for byte: the key's line is replaced, or the key is added at the
    # end of [attachment], or the section is added at the end; owner and mode kept, one move
    local mb="$1" t
    t=$(mktemp "$CONF.XXXXXX") || { warn "cannot write next to $CONF: the attachment limit is not changed"; return 1; }
    awk -v mb="$mb" '
        /^[[:space:]]*\[/ {
            if (s && !done) { print "MAX_SIZE = " mb; done = 1 }
            s = ($0 ~ /^[[:space:]]*\[attachment\][[:space:]]*$/); if (s) seen = 1
            print; next }
        s && !done && /^[[:space:]]*MAX_SIZE[[:space:]]*=/ { print "MAX_SIZE = " mb; done = 1; next }
        s && done && /^[[:space:]]*MAX_SIZE[[:space:]]*=/ { next }
        { print }
        END {
            if (s && !done) { print "MAX_SIZE = " mb }
            else if (!seen) { print ""; print "[attachment]"; print "MAX_SIZE = " mb } }' "$CONF" > "$t" \
        || { rm -f "$t"; warn "cannot write next to $CONF: the attachment limit is not changed"; return 1; }
    chown --reference="$CONF" "$t" 2>/dev/null || chown root:"$GIT_USER" "$t" 2>/dev/null || true
    chmod --reference="$CONF" "$t" 2>/dev/null || chmod 640 "$t" 2>/dev/null || true
    if ! mv -f "$t" "$CONF"; then
        rm -f "$t"; warn "cannot replace $CONF: the attachment limit is not changed"; return 1
    fi
}
ATTACH_TO=""                                 # attach_plan's answer: the MB to write ('' = nothing to change)
attach_plan() {                              # attach_plan <release>: decide only (prints what it found); 0 = a change is due
    local need big cur eff
    ATTACH_TO=""
    read -r need big <<< "$(attach_need "$1")"
    cur="$(attach_current)"
    if [ -z "$cur" ]; then
        eff=$ATTACH_DEFAULT_MB
    elif [[ "$cur" =~ ^[0-9]{1,9}$ ]]; then
        eff=$cur
    else
        warn "app.ini's [attachment] MAX_SIZE ($(printf '%s' "$cur" | tr -cd '[:print:]' | cut -c1-40)) is not a number of MB: it is replaced"
        eff=0
    fi
    if [ "$eff" -ge "$need" ]; then
        ok "attachment limit: $eff MB is enough (the release's largest file is $big MB)"
        return 1
    fi
    ATTACH_TO="$need"
    ATTACH_FROM="${cur:-$ATTACH_DEFAULT_MB (default)}"
    ATTACH_BIG="$big"
    return 0
}
attach_apply() {                             # attach_apply: write attach_plan's value; 0 = written
    [ -n "$ATTACH_TO" ] || return 1
    set_attach_max "$ATTACH_TO" || return 1
    ok "attachment limit: MAX_SIZE $ATTACH_FROM → $ATTACH_TO MB (the release's largest file is $ATTACH_BIG MB)"
    return 0
}
write_app_ini() {                            # write_app_ini <ip> <http port> <ssh port>
    local ip="$1" hp="$2" sp="$3" sk="" it="" jw="" lj="" md="$MIRROR_DOMAINS"
    if [ -f "$CONF" ]; then
        [ -n "$md" ] || md=$(sed -n 's/^ALLOWED_DOMAINS *= *//p' "$CONF" | head -1)
        sk=$(sed -n 's/^SECRET_KEY *= *//p' "$CONF" | head -1)
        it=$(sed -n 's/^INTERNAL_TOKEN *= *//p' "$CONF" | head -1)
        jw=$(sed -n 's/^JWT_SECRET *= *//p' "$CONF" | head -1)
        lj=$(sed -n 's/^LFS_JWT_SECRET *= *//p' "$CONF" | head -1)
    fi
    sk="${sk:-$("$BIN" generate secret SECRET_KEY)}"
    it="${it:-$("$BIN" generate secret INTERNAL_TOKEN)}"
    jw="${jw:-$("$BIN" generate secret JWT_SECRET)}"
    lj="${lj:-$("$BIN" generate secret LFS_JWT_SECRET)}"
    if [ -z "$md" ]; then
        md="$DEFAULT_MIRROR_DOMAINS"
    elif ! md_ok "$md"; then
        warn "app.ini's ALLOWED_DOMAINS ($md) is not a plain list: using $DEFAULT_MIRROR_DOMAINS (git-server.sh install --mirror-domains sets another)"
        md="$DEFAULT_MIRROR_DOMAINS"
    fi
    # v0.181.359: the attachment limit this release's files need, never below a value the
    # old app.ini had (an owner may have raised it)
    local am cam
    read -r am cam <<< "$(attach_need "$VERSION")"
    cam="$(attach_current)"
    if [[ "$cam" =~ ^[0-9]{1,9}$ ]] && [ "$cam" -gt "$am" ]; then am=$cam; fi
    local t; t=$(mktemp /etc/forgejo/app.ini.XXXXXX)
    cat > "$t" <<EOF
APP_NAME = Foundry git
RUN_USER = $GIT_USER
RUN_MODE = prod
WORK_PATH = $WORK

[server]
PROTOCOL = https
DOMAIN = $ip
HTTP_ADDR = $ip
HTTP_PORT = $hp
ROOT_URL = https://$ip:$hp/
CERT_FILE = /etc/forgejo/tls/cert.pem
KEY_FILE = /etc/forgejo/tls/key.pem
START_SSH_SERVER = true
SSH_DOMAIN = $ip
SSH_LISTEN_HOST = $ip
SSH_PORT = $sp
SSH_LISTEN_PORT = $sp
SSH_SERVER_HOST_KEYS = ssh/foundry_ed25519
OFFLINE_MODE = true
LFS_START_SERVER = true
LFS_JWT_SECRET = $lj

[database]
DB_TYPE = sqlite3
PATH = $WORK/data/forgejo.db

[security]
INSTALL_LOCK = true
SECRET_KEY = $sk
INTERNAL_TOKEN = $it

[oauth2]
JWT_SECRET = $jw

[service]
DISABLE_REGISTRATION = true
REQUIRE_SIGNIN_VIEW = true
DEFAULT_KEEP_EMAIL_PRIVATE = true
ENABLE_NOTIFY_MAIL = false

[repository]
DEFAULT_PRIVATE = private
ROOT = $WORK/data/forgejo-repositories

[attachment]
MAX_SIZE = $am

[mirror]
ENABLED = true
DEFAULT_INTERVAL = 10m
MIN_INTERVAL = 10m

[migrations]
ALLOW_LOCALNETWORKS = false
ALLOWED_DOMAINS = $md

[actions]
ENABLED = false

[log]
MODE = file
LEVEL = Info
EOF
    chown root:"$GIT_USER" "$t"; chmod 640 "$t"; mv -f "$t" "$CONF"
}
do_install() {
    need_root
    command -v apt-get >/dev/null || die "this installer is for Debian (13): no apt-get"
    say ""
    say "Foundry LAN git server (Forgejo) installer v$VERSION"
    say "---------------------------------------------------"
    local old_router; old_router="$(envget "$STATE/router.env" FOUNDRY_URL)"
    [ -n "$ROUTER" ] || ROUTER="$old_router"
    if [ -z "$ROUTER" ]; then read -r -p "Foundry router's HTTPS address (e.g. https://192.168.0.10:11436): " ROUTER || true; fi
    [ -n "$ROUTER" ] || die "no router address"
    ROUTER="${ROUTER%/}"
    case "$ROUTER" in https://*) ;; http://*) die "the git server enrols over HTTPS only: use the router's HTTPS address (Access → Secrets → Transport)" ;;
        *) ROUTER="https://$ROUTER" ;; esac
    local no_pin=0
    if [ "$FINGERPRINT" = none ]; then FINGERPRINT=""; no_pin=1    # the stored one is forgotten; nothing is asked
    elif [ -z "$FINGERPRINT" ]; then FINGERPRINT="$(envget "$STATE/router.env" FOUNDRY_TLS_FINGERPRINT)"; fi
    FINGERPRINT="$(printf '%s' "$FINGERPRINT" | tr -d ': ' | tr '[:lower:]' '[:upper:]')"
    [ -z "$FINGERPRINT" ] || [[ "$FINGERPRINT" =~ ^[0-9A-F]{64}$ ]] || bad "--fingerprint: the router certificate's SHA-256 (64 hex characters)"
    local code=""
    if [ "$CODE_STDIN" = 1 ]; then read -r code || true
    else read -r -s -p "Enrollment code from Access → Git servers (typing is hidden): " code || true; echo; fi
    [ -n "$code" ] || die "no enrollment code"

    say ""; say "== packages"
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git git-lfs curl openssl python3 \
        sqlite3 unzip openssh-client ca-certificates >/dev/null
    ok "git, git-lfs, openssl, sqlite3, python3"
    # (here, not earlier: a new machine has curl and the list of trusted authorities only now)
    if [ -z "$FINGERPRINT" ] && ! router_trusted "$ROUTER"; then
        [ "$no_pin" = 0 ] || die "the router's certificate is not trusted here (${TLS_WHY}). With --fingerprint none only a trusted certificate counts: is the address your DNS name, and its certificate in date?"
        [ "$CODE_STDIN" = 0 ] || bad "--code-stdin needs --fingerprint (the router certificate's SHA-256): this machine does not trust it by itself (${TLS_WHY})"
        FINGERPRINT="$(router_fp "$ROUTER" || true)"
        [ -n "$FINGERPRINT" ] || die "cannot read the router's certificate at $ROUTER"
        say "   router certificate SHA-256: $(printf '%s' "$FINGERPRINT" | sed 's/../&:/g; s/:$//')"
        say "   This machine does not trust it by itself (${TLS_WHY})."
        say "   If you gave your DNS name, stop: a trusted certificate asks nothing, so something is"
        say "   wrong there."
        local yn=""
        read -r -p "   Same as Access → Secrets → Transport shows? [y/N] " yn || true
        [ "$yn" = y ] || [ "$yn" = Y ] || die "stopped: the router's certificate was not confirmed"
    fi
    id "$GIT_USER" >/dev/null 2>&1 || adduser --system --shell /bin/bash --group --disabled-password \
        --home "$WORK" "$GIT_USER" >/dev/null
    mkdir -p "$WORK"/{custom,data,log} "$WORK/data/ssh" /etc/forgejo/tls "$STATE" "$RUNDIR"
    chown -R "$GIT_USER:$GIT_USER" "$WORK"; chmod 750 "$WORK"
    chmod 700 "$STATE" "$RUNDIR"; chown root:"$GIT_USER" /etc/forgejo; chmod 750 /etc/forgejo

    say ""; say "== Forgejo"
    local v="$FJ_VERSION"
    [ -n "$v" ] || v="$(envget "$STATE/git.env" FJ_VERSION)"
    if [ -n "$v" ] && [ "$(fj_installed)" = "$v" ]; then
        ok "Forgejo $v already here"
    else
        [ -n "$v" ] || v="$(fj_latest || true)"
        [ -n "$v" ] || die "cannot read Forgejo's newest release from codeberg.org (give --forgejo-version)"
        case "$v" in [0-9]*.[0-9]*.[0-9]*) ;; *) die "codeberg.org named an odd Forgejo version ($v): give --forgejo-version" ;; esac
        fetch_forgejo "$v"
        systemctl stop forgejo 2>/dev/null || true
        mv -f "$BIN.new" "$BIN"
    fi

    local ip hp sp
    ip="$(lan_ip || true)"; [ -n "$ip" ] || die "cannot find this machine's LAN address"
    hp="${HTTP_PORT:-$(envget "$STATE/git.env" FJ_HTTP_PORT)}"; hp="${hp:-3000}"
    sp="${SSH_PORT:-$(envget "$STATE/git.env" FJ_SSH_PORT)}"; sp="${sp:-2222}"
    if [ ! -f /etc/forgejo/tls/cert.pem ]; then
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
            -subj "/CN=$(hostname)" -addext "subjectAltName=IP:$ip,DNS:$(hostname)" \
            -keyout /etc/forgejo/tls/key.pem -out /etc/forgejo/tls/cert.pem 2>/dev/null
        chown root:"$GIT_USER" /etc/forgejo/tls/key.pem; chmod 640 /etc/forgejo/tls/key.pem
        ok "a certificate for $ip (10 years)"
    fi
    if [ ! -f "$WORK/data/ssh/foundry_ed25519" ]; then
        as_git ssh-keygen -q -t ed25519 -N "" -C "foundry-git" -f "$WORK/data/ssh/foundry_ed25519"
    fi
    write_app_ini "$ip" "$hp" "$sp"
    write_unit_files
    systemctl enable forgejo >/dev/null 2>&1 || true
    systemctl restart forgejo                # app.ini may have changed
    local url="https://$ip:$hp"
    wait_up "$url" || die "Forgejo did not answer at $url (journalctl -u forgejo)"
    ok "Forgejo answers at $url (LAN only, registration closed)"
    envset "$STATE/git.env" FJ_URL "$url"
    envset "$STATE/git.env" FJ_HTTP_PORT "$hp"
    envset "$STATE/git.env" FJ_SSH_PORT "$sp"
    envset "$STATE/git.env" FJ_VERSION "$v"

    say ""; say "== the admin user"
    local admin="${ADMIN:-$(envget "$STATE/git.env" FJ_ADMIN)}"
    if [ -z "$admin" ] && [ "$CODE_STDIN" = 0 ]; then read -r -p "Forgejo admin user name [victor]: " admin || true; fi
    admin="${admin:-victor}"
    [[ "$admin" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$ ]] || die "admin name: letters, digits, _ . -"
    case "${admin,,}" in admin|api|assets|user|org|explore|login|ghost) die "Forgejo keeps the name $admin for itself: choose another" ;; esac
    if fj admin user list --admin 2>/dev/null | awk 'NR > 1 {print $2}' | grep -qx "$admin"; then
        ok "$admin is already an admin"
    else
        # v0.181.372: not --must-change-password: Forgejo then refuses this admin's API token with
        # 403 until the change, so the router could not enrol the server
        say "   Making $admin. Its password is random and shown ONCE below: store it in your password manager, or sign in and change it."
        fj admin user create --admin --username "$admin" --email "$admin@foundry.lan" \
            --random-password --must-change-password=false
    fi
    envset "$STATE/git.env" FJ_ADMIN "$admin"

    say ""; say "== backups"
    local bd="${BACKUP_DIR:-$(envget "$STATE/git.env" BACKUP_DIR)}"
    if [ -z "$bd" ] && [ -t 0 ] && [ "$CODE_STDIN" = 0 ]; then
        read -r -p "NAS folder for the nightly backups, mounted in this LXC (Enter = none yet): " bd || true
    fi
    if [ -n "$bd" ]; then
        [ -d "$bd" ] || warn "$bd does not exist yet: mount it before the first backup (03:15)"
        envset "$STATE/git.env" BACKUP_DIR "$bd"
    else
        warn "no NAS folder: backups stay on this server and the router says so (git-server.sh install --backup-dir <folder> sets it)"
    fi

    say ""; say "== enrolling with the router"
    write_api
    local fp token
    fp=$(python3 "$API" fingerprint /etc/forgejo/tls/cert.pem)
    token=$(fj admin user generate-access-token --username "$admin" \
        --token-name "foundry-router-$(date +%Y%m%d%H%M%S)" --scopes all --raw) \
        || die "could not make the admin's API token"
    printf '%s\n%s\n' "$code" "$token" | ROUTER="$ROUTER" FINGERPRINT="$FINGERPRINT" \
        OUT="$STATE/router.env" FJ_URL="$url" FJ_SSH_PORT="$sp" \
        FJ_HOST_KEY="$WORK/data/ssh/foundry_ed25519.pub" FJ_FP="$fp" FJ_ADMIN="$admin" \
        FJ_VERSION="$v" FOUNDRY_VERSION="$VERSION" python3 "$API" enroll \
        || { token=""; die "not enrolled (Forgejo runs; fix the reason and run this again with a new code if it was spent). The token made for this try stays in Forgejo: remove it under the admin's Settings → Applications"; }
    token=""; code=""
    systemctl enable --now foundry-git-backup.timer foundry-git-report.timer >/dev/null 2>&1 || true
    /usr/local/sbin/git-server.sh report >/dev/null 2>&1 || warn "the first report failed: the timer tries again in 5 minutes"

    say ""
    say "Done. Forgejo: $url  (git over ssh: port $sp)"
    say "  certificate SHA-256: $(python3 - "$fp" <<'PY'
import sys; f = sys.argv[1]; print(":".join(f[i:i + 2] for i in range(0, len(f), 2)))
PY
)"
    say "  ssh host key: $(ssh-keygen -lf "$WORK/data/ssh/foundry_ed25519.pub" | awk '{print $2}')"
    say "  Sign in at $url as $admin and change the password. Access → Git servers shows the server."
}

do_update() {
    need_root
    [ -f "$CONF" ] || die "Forgejo is not installed here: git-server.sh install"
    local v cur
    v="${FJ_VERSION:-$(fj_latest || true)}"
    [ -n "$v" ] || die "cannot read Forgejo's newest release (give --forgejo-version)"
    cur="$(envget "$STATE/git.env" FJ_VERSION)"
    say "== a backup before the update"
    do_backup
    case "$v" in [0-9]*.[0-9]*.[0-9]*) ;; *) die "codeberg.org named an odd Forgejo version ($v): give --forgejo-version" ;; esac
    # v0.181.359: the attachment limit the router's release needs (its copy job uploads the
    # release's files here); only that key changes, and Forgejo restarts only when it did
    local arel=""
    if [ -f "$STATE/router.env" ]; then
        write_api
        arel=$(OUT="$STATE/router.env" python3 "$API" version 2>/dev/null || true)
    fi
    [[ "$arel" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]] || arel="$VERSION"
    attach_plan "$arel" || true
    if [ "$v" != "$cur" ]; then
        fetch_forgejo "$v"                   # Forgejo keeps running while it downloads
        attach_apply || true                 # the restart below picks it up
        systemctl stop forgejo
        cp -f "$BIN" "$BIN.old"
        mv -f "$BIN.new" "$BIN"
        systemctl start forgejo || true
        if ! wait_up "$(envget "$STATE/git.env" FJ_URL)"; then
            systemctl stop forgejo || true
            mv -f "$BIN.old" "$BIN"
            systemctl start forgejo || true
            if wait_up "$(envget "$STATE/git.env" FJ_URL)"; then
                die "Forgejo $v did not start (journalctl -u forgejo): Forgejo $cur is back"
            fi
            die "Forgejo $v did not start, and $cur does not start on the database $v changed: restore today's dump (git-server.sh restore --from <the newest forgejo-dump-*.zip> --yes-replace-everything)"
        fi
        envset "$STATE/git.env" FJ_VERSION "$v"
        ok "Forgejo $cur → $v (the old binary is at $BIN.old)"
    else
        ok "Forgejo $v is the newest"
        if attach_apply; then
            if systemctl restart forgejo && wait_up "$(envget "$STATE/git.env" FJ_URL)"; then
                ok "Forgejo restarted with the new attachment limit"
            else
                warn "Forgejo did not answer after the restart for the attachment limit (journalctl -u forgejo)"
            fi
        fi
    fi
    if [ -z "${FOUNDRY_REPO:-}" ] && [ -f "$STATE/router.env" ]; then
        local rv new
        write_api
        rv=$(OUT="$STATE/router.env" python3 "$API" version 2>/dev/null || true)
        [[ "$rv" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || rv=""
        if [ -n "$rv" ] && [ "$rv" != "$VERSION" ]; then
            new=$(mktemp)
            if curl -fsSLo "$new" "https://raw.githubusercontent.com/Vipast82/foundry-router/v$rv/install/git-server.sh"; then
                local want got sd sig_bad=""
                if [ -n "$RELEASE_SIGNERS" ]; then
                    # a key is pinned: check the exact bytes downloaded, then read that file's
                    # text; a failed check keeps this copy (the update itself is done)
                    # (the update itself is done, so a temp folder that cannot be made keeps this
                    # copy instead of stopping before the report)
                    want=""; sd=$(mktemp -d) || sd=""
                    [ -n "$sd" ] || warn "cannot make a temp folder for v$rv's SHA256SUMS"
                    [ -z "$sd" ] || curl -fsSL -m 20 --max-filesize 1048576 -o "$sd/SHA256SUMS" "https://github.com/Vipast82/foundry-router/releases/download/v$rv/SHA256SUMS" 2>/dev/null \
                        || rm -f "$sd/SHA256SUMS"
                    if [ -z "$sd" ] || ! ( sums_sig_check "$rv" "$sd/SHA256SUMS" ); then
                        sig_bad=1
                    elif [ -f "$sd/SHA256SUMS" ]; then
                        want=$(awk '$2 ~ /(^|[*\/])git-server\.sh$/ {print $1; exit}' < "$sd/SHA256SUMS" || true)
                    fi
                    [ -z "$sd" ] || rm -rf "$sd"
                else
                    want=$(curl -fsSL -m 20 "https://github.com/Vipast82/foundry-router/releases/download/v$rv/SHA256SUMS" 2>/dev/null \
                           | awk '$2 ~ /(^|[*\/])git-server\.sh$/ {print $1; exit}' || true)
                fi
                got=$(sha256sum "$new" | cut -d' ' -f1)
                if [ -n "$sig_bad" ]; then
                    warn "v$rv's SHA256SUMS could not be checked or failed its signature check (above): kept v$VERSION"
                elif [ -n "$want" ] && [ "${got,,}" = "${want,,}" ]; then
                    install -m 0755 "$new" /usr/local/sbin/git-server.sh
                    ok "git-server.sh v$rv (SHA-256 checked)"
                else
                    warn "v$rv's git-server.sh did not match its published SHA-256: kept v$VERSION"
                fi
            fi
            rm -f "$new"
        fi
    fi
    do_report || true
}

mkdir -p "$RUNDIR" 2>/dev/null || true
case "$CMD" in
    install) do_install ;;
    update)  do_update ;;
    backup)  do_backup ;;
    restore) do_restore ;;
    status)  do_status ;;
    report)  do_report ;;
esac
