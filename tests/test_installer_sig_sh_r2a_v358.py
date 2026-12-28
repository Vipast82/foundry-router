"""v0.181.358 (phase 8 R2a, D66): every sh installer that reads a release's SHA256SUMS can check
its signature, but no key is pinned yet.

Each script carries the constants RELEASE_SIGNERS='' and SIGS_FROM='' and one shared function,
sums_sig_check (the same text in all six). With the shipped constants nothing changes: no
SHA256SUMS.sig is fetched and SHA256SUMS is read as before. With a key pinned (only by editing
the constant lines; never from the environment) and a release at or after SIGS_FROM, the exact
SHA256SUMS bytes downloaded are checked with `ssh-keygen -Y verify` before anything uses them.

The scripts run here for real under Git bash, PATH holding only stand-ins (curl serving the
router's /health, the raw files, SHA256SUMS and SHA256SUMS.sig; pct, pveam, pvesm, pvesh, openssl,
ip, id, python3, install) and wrappers for the coreutils they use. ssh-keygen is Git's real one.
The check is turned on in a COPY of each script by rewriting its two constant lines. The test
keys are made by ssh-keygen in pytest's temp folder and never leave it.

git-server.sh's self-update runs inside `update` after Forgejo's own update, as root with a real
Forgejo, so its self-update block is cut from the script's text and run with the script's own
helpers and shared block (the same text the script runs)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.release_key import unpinned
from tests.stand_in import stand_in as _write

ROOT = Path(__file__).resolve().parents[1]

SCRIPTS = {
    "ws": "install/workstation.sh",
    "sh": "contrib/studio-slot/proxmox/setup-host.sh",
    "cws": "install/create-workstation-lxc.sh",
    "csl": "contrib/studio-slot/proxmox/create-slot-lxc.sh",
    "cgit": "install/create-git-lxc.sh",
    "gsrv": "install/git-server.sh",
}
# the file each one checks against SHA256SUMS
CHECKED = {
    "ws": "install/workstation.sh",
    "sh": "contrib/studio-slot/proxmox/setup-host.sh",
    "cws": "install/workstation.sh",
    "csl": "contrib/studio-slot/proxmox/setup-host.sh",
    "cgit": "install/git-server.sh",
    "gsrv": "install/git-server.sh",
}
KINDS = sorted(SCRIPTS)
SIGS_FROM = "0.181.9400"            # what a pinned copy here says
REL = "0.181.9400"                  # a release that needs a signature (== SIGS_FROM)
BEFORE = "0.181.9399"               # a release before SIGS_FROM
SUMS_URL = "https://github.com/Vipast82/foundry-router/releases/download/v{rv}/SHA256SUMS"
BLOCK_START = "# ---- release signature"
BLOCK_END = "# ---- end release signature\n"
OK_LINE = "v{rv}'s SHA256SUMS is signed by the release key"
BAD_SIG = "v{rv}'s SHA256SUMS is not signed by the release key (its signature does not verify): stopped, nothing changed"
NO_SIG = ("v{rv}'s SHA256SUMS is not signed, or its signature could not be read: stopped, nothing changed. "
          "Try again in a few minutes")
NO_SIG_WARN = "!!! v{rv}'s SHA256SUMS is NOT VERIFIED: its signature (SHA256SUMS.sig) could not be read, and"
NO_KEYGEN = "cannot check v{rv}'s SHA256SUMS signature: there is no ssh-keygen with -Y verify here"
NO_KEYGEN_WARN = "!!! v{rv}'s SHA256SUMS is NOT VERIFIED: there is no ssh-keygen with -Y verify here, and"


def _usr_bash() -> str:
    """Git's usr/bin bash (it keeps PATH as given; Git's bin/bash.exe puts /usr/bin first)."""
    cands = [r"C:\Program Files\Git\usr\bin\bash.exe"]
    git = shutil.which("git")
    if git:
        g = Path(git).resolve()
        cands += [str(p / "usr" / "bin" / "bash.exe") for p in (g.parent.parent, g.parent.parent.parent)]
    cands.append("/usr/bin/bash")
    for b in cands:
        if b and os.path.exists(b):
            try:
                v = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                continue
            if "GNU bash" in v.stdout:
                return b
    return ""


BASH = _usr_bash()


def _ssh_keygen() -> str:
    if not BASH:
        return ""
    for name in ("ssh-keygen.exe", "ssh-keygen"):
        p = Path(BASH).parent / name
        if p.exists():
            return str(p)
    return ""


SSHKG = _ssh_keygen()
needs_bash = pytest.mark.skipif(not BASH or not SSHKG, reason="no GNU bash with ssh-keygen")


def _posix(p) -> str:
    return str(p).replace("\\", "/")


def _text(rel: str) -> str:
    """With no release key (v0.181.365 pins one: tests/test_release_key_r2b_v364.py)."""
    return unpinned((ROOT / rel).read_bytes().decode("utf-8"))


# --------------------------------------------------------------------------- stand-ins

TOOLS = ("awk", "sed", "cut", "sha256sum", "mktemp", "rm", "cp", "cmp", "cat", "dirname", "basename",
         "tail", "head", "sort", "grep", "seq", "tr", "nproc", "mkdir", "chmod", "ls")

CURL = r'''#!/usr/bin/bash
_l="curl"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
out=""; url=""
while [ $# -gt 0 ]; do
    case "$1" in
        -o|-*o) out="$2"; shift 2; continue ;;
        -m|--max-filesize) shift 2; continue ;;
        -*) ;;
        *) url="$1" ;;
    esac
    shift
done
serve() {
    [ -f "$1" ] || exit 22
    if [ -n "$out" ]; then /usr/bin/cp "$1" "$out"; else /usr/bin/cat "$1"; fi
}
case "$url" in
    */health) serve "$STUB_DIR/health" ;;
    https://github.com/Vipast82/foundry-router/releases/download/*/SHA256SUMS.sig) serve "$STUB_DIR/sig" ;;
    https://github.com/Vipast82/foundry-router/releases/download/*/SHA256SUMS) serve "$STUB_DIR/sums" ;;
    https://raw.githubusercontent.com/Vipast82/foundry-router/*/install/pins.env) serve "$STUB_DIR/pins" ;;
    https://raw.githubusercontent.com/Vipast82/foundry-router/*) serve "$STUB_DIR/raw" ;;
    *) exit 6 ;;
esac
'''

PCT = r'''#!/usr/bin/bash
_l="pct"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
case "$1" in
    status) exit 2 ;;
    push) /usr/bin/cp "$3" "$STUB_DIR/pushed" ;;
    exec) case " $* " in *" /root/"*) /usr/bin/cat > "$STUB_DIR/stdin" ;; esac ;;
esac
exit 0
'''

PVEAM = r'''#!/usr/bin/bash
_l="pveam"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
case "$1" in
    available|list) echo "system          debian-13-standard_13.1-2_amd64.tar.zst" ;;
esac
exit 0
'''

PVESM = r'''#!/usr/bin/bash
_l="pvesm"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
echo "Name Type Status Total Used Available %"
echo "local dir active 100 1 99 1%"
'''

OPENSSL = r'''#!/usr/bin/bash
printf -v a ' [%s]' "$@"; echo "openssl$a" >> "$STUB_LOG"      # one write: two of them run in one pipe
/usr/bin/cat > /dev/null
case "$1" in
    s_client) echo "-----BEGIN CERTIFICATE-----" ;;
    x509) echo "sha256 Fingerprint=AB:CD:EF" ;;
esac
'''

# python3: `-c` runs for real (the create scripts read /health with it); anything else is the
# pinned /health read of create-git-lxc.sh or git-server.sh's `api.py version`: the release
PYTHON3 = '''#!/usr/bin/bash
case "${1:-}" in -c) exec "%s" "$@" ;; esac
[ "${1:-}" = - ] && /usr/bin/cat > /dev/null
echo "$STUB_VERSION"
''' % _posix(sys.executable)

INSTALL = r'''#!/usr/bin/bash
_l="install"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
/usr/bin/cp "$3" "$STUB_DIR/installed"
'''

# an ssh-keygen before OpenSSH 8.1: no -Y at all
OLD_KEYGEN = r'''#!/usr/bin/bash
echo "ssh-keygen [$*]" >> "$STUB_LOG"
echo "unknown option -- Y" >&2
echo "usage: ssh-keygen [-q] [-b bits] [-t dsa | ecdsa | ed25519 | rsa] [-f output_keyfile]" >&2
exit 1
'''


# --------------------------------------------------------------------------- keys (temp only)

class Keys:
    def __init__(self, d: Path):
        self.d = d
        for name in ("release", "other"):
            subprocess.run([SSHKG, "-q", "-t", "ed25519", "-N", "", "-C", f"test-{name}",
                            "-f", _posix(d / name)], check=True, capture_output=True, timeout=60)
        self.release = self._pub("release")
        self.other = self._pub("other")
        self.n = 0

    def _pub(self, name: str) -> str:
        f = (self.d / f"{name}.pub").read_text(encoding="utf-8").split()
        return f"{f[0]} {f[1]}"

    def sign(self, data: bytes, key: str = "release") -> bytes:
        self.n += 1
        f = self.d / f"msg{self.n}"
        f.write_bytes(data)
        r = subprocess.run([SSHKG, "-Y", "sign", "-n", "foundry-release", "-f", _posix(self.d / key),
                            _posix(f)], capture_output=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return (self.d / f"msg{self.n}.sig").read_bytes()


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    if not SSHKG:
        pytest.skip("no ssh-keygen")
    return Keys(tmp_path_factory.mktemp("keys"))


def _pinned(text: str, signers: str, sigs_from: str = SIGS_FROM) -> str:
    assert text.count("\nRELEASE_SIGNERS=''\n") == 1 and text.count("\nSIGS_FROM=''\n") == 1
    return (text.replace("\nRELEASE_SIGNERS=''\n", f"\nRELEASE_SIGNERS='{signers}'\n", 1)
                .replace("\nSIGS_FROM=''\n", f"\nSIGS_FROM='{sigs_from}'\n", 1))


# --------------------------------------------------------------------------- the runs

RAW = b"#!/bin/bash\necho RAN NEW\n"
PINS = b"NODE_VERSION=22.21.0\n"


def sums_for(kind: str, commit: str | None = None, rv: str = REL, signed_lines: bool = True) -> bytes:
    """A release's SHA256SUMS as CI writes it: the files' lines, then `@release  <rv>` and
    `@file  SHA256SUMS` (signed_lines), then the `@commit` line when given."""
    lines = [("1" * 64, "install/workstation.ps1"), (hashlib.sha256(RAW).hexdigest(), CHECKED[kind])]
    if kind == "ws":
        lines.append((hashlib.sha256(PINS).hexdigest(), "install/pins.env"))
    else:
        lines.append(("2" * 64, "install/pins.env"))
    text = "".join(f"{h}  {p}\n" for h, p in lines)
    if signed_lines:
        text += f"@release  {rv}\n@file  SHA256SUMS\n"
    if commit is not None:
        text += commit
    return text.encode("utf-8")


class Run:
    def __init__(self, kind: str, r: subprocess.CompletedProcess, d: Path, tmp: Path):
        self.kind, self.rc, self.d, self.tmp = kind, r.returncode, d, tmp
        self.out = r.stdout.decode("utf-8", "replace")
        self.err = r.stderr.decode("utf-8", "replace")
        self.log = (d / "log").read_text(encoding="utf-8") if (d / "log").exists() else ""

    @property
    def text(self) -> str:
        return self.out + self.err + "\n--- log\n" + self.log

    @property
    def went_on(self) -> bool:
        """The checked installer was used: run (ws, sh), the container made (cws, csl, cgit) or
        the new copy installed (gsrv)."""
        if self.kind in ("ws", "sh"):
            return "RAN NEW" in self.out
        if self.kind == "gsrv":
            return "install [" in self.log
        return "pct [create]" in self.log

    @property
    def sig_fetches(self) -> int:
        return len([ln for ln in self.log.splitlines()
                    if ln.startswith("curl ") and ln.endswith("/SHA256SUMS.sig]")])

    def sums_calls(self) -> list[str]:
        return [ln for ln in self.log.splitlines() if ln.startswith("curl ") and ln.endswith("/SHA256SUMS]")]

    def leftovers(self) -> list[str]:
        """sums_sig_check's and the pinned read's temp folders (mktemp -d: tmp.*), removed on
        every path."""
        return sorted(p.name for p in (self.tmp / "t").glob("tmp.*"))


def _gsrv_harness(text: str, state: Path) -> str:
    """git-server.sh's self-update block, run with the script's own helpers and shared block."""
    helpers = "\n".join(ln for ln in text.splitlines() if ln.startswith(("say()", "ok()", "warn()", "die()")))
    a, b = text.index(BLOCK_START), text.index(BLOCK_END) + len(BLOCK_END)
    version = re.search(r'^VERSION="[^"]*"', text, re.M).group(0)
    i = text.index('    if [ -z "${FOUNDRY_REPO:-}" ] && [ -f "$STATE/router.env" ]; then')
    j = text.index("    do_report || true", i)
    return ("set -euo pipefail\n" + helpers + "\n" + text[a:b] + version + "\n"
            + f'STATE="{_posix(state)}"; API="{_posix(state)}/api.py"\n'
            + "write_api() { :; }\nselfupd() {\n" + text[i:j] + "}\nselfupd\necho HARNESS-END\n")


def run(tmp: Path, kind: str, *, text: str | None = None, rv: str = REL, sums: bytes | None = None,
        sig: bytes | None = None, keygen: str = "real", health: str | None = None,
        mktemp_fail: bool = False, **env) -> Run:
    """Run one script (its shipped text, or `text`) with the stand-ins. `sums` and `sig` are the
    served SHA256SUMS and SHA256SUMS.sig (None: not published, curl exit 22). `health` is the
    router's /health answer as given (default: {"version": rv}); `mktemp_fail` makes a plain
    `mktemp -d` (the pinned read's and sums_sig_check's) fail."""
    n = 0
    while (tmp / f"r{n}").exists():          # a fresh folder (and log) for each run
        n += 1
    tmp = tmp / f"r{n}"
    d, b, rundir = tmp / "stub", tmp / "bin", tmp / "run"
    for x in (d, b, rundir, tmp / "t", tmp / "state"):
        x.mkdir(parents=True, exist_ok=True)
    for t in TOOLS:
        _write(b / t, f'#!/usr/bin/bash\nexec /usr/bin/{t} "$@"\n')
    if mktemp_fail:
        _write(b / "mktemp", '#!/usr/bin/bash\n[ "$*" = -d ] && { echo "mktemp [-d] failed" >> "$STUB_LOG"; exit 1; }\n'
                             'exec /usr/bin/mktemp "$@"\n')
    _write(b / "bash", '#!/usr/bin/bash\nexec /usr/bin/bash "$@"\n')
    if keygen == "real":
        _write(b / "ssh-keygen", '#!/usr/bin/bash\necho "ssh-keygen [$*]" >> "$STUB_LOG"\n'
                                 'exec /usr/bin/ssh-keygen "$@"\n')
    elif keygen == "old":
        _write(b / "ssh-keygen", OLD_KEYGEN)
    _write(b / "curl", CURL)
    _write(b / "pct", PCT)
    _write(b / "pveam", PVEAM)
    _write(b / "pvesm", PVESM)
    _write(b / "openssl", OPENSSL)
    _write(b / "python3", PYTHON3)
    _write(b / "install", INSTALL)
    _write(b / "pvesh", '#!/usr/bin/bash\necho "pvesh $*" >> "$STUB_LOG"\necho 201\n')
    _write(b / "ip", '#!/usr/bin/bash\necho "default via 192.168.0.1 dev vmbr0"\n')
    _write(b / "id", '#!/usr/bin/bash\n[ "${1:-}" = -u ] && { echo 0; exit 0; }\nexit 1\n')
    _write(b / "sleep", '#!/usr/bin/bash\nexit 0\n')

    _write(d / "health", health if health is not None else json.dumps({"version": rv}))
    _write(d / "raw", RAW)
    (d / "pins").write_bytes(PINS)
    if sums is not None:
        (d / "sums").write_bytes(sums)
    if sig is not None:
        (d / "sig").write_bytes(sig)

    body = text if text is not None else _text(SCRIPTS[kind])
    answers: list[str] = []
    if kind == "gsrv":
        _write(tmp / "state" / "router.env", "FOUNDRY_URL=https://192.168.0.10:11436\n")
        script = _write(rundir / "harness.sh", _gsrv_harness(body, tmp / "state"))
        args = [BASH, _posix(script)]
    else:
        script = rundir / Path(SCRIPTS[kind]).name
        script.write_bytes(body.encode("utf-8"))
        args = [BASH, _posix(script)]
        if kind in ("ws", "sh"):
            args += ["--router", "http://192.168.0.10:11435"]
        elif kind in ("cws", "csl"):
            answers = [""] * 9 + ["http://192.168.0.10:11435", "FNDR-CODE-1234"]
            if kind == "csl":                 # sizes every machine meets: no "install anyway?"
                args += ["--min-cores", "1", "--min-ram-gb", "1", "--min-disk-gb", "1",
                         "--host-cores", "0", "--host-ram-gb", "0"]
        else:                                 # cgit: 9 sizes, router, code, admin, backups, the certificate
            answers = [""] * 9 + ["https://192.168.0.10:11436", "FNDR-CODE-1234", "", "", "y"]
    base_env = {"PATH": str(b), "STUB_LOG": _posix(d / "log"), "STUB_DIR": _posix(d),
                "STUB_VERSION": rv, "TEMP": str(tmp / "t"), "TMP": str(tmp / "t"),
                "TMPDIR": _posix(tmp / "t"), "LC_ALL": "C",
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PYTHONIOENCODING": "utf-8"}
    # bytes: text mode would send CRLF on Windows, and read would keep the CR
    r = subprocess.run(args, input=("\n".join(answers) + "\n").encode("utf-8"), capture_output=True,
                       timeout=180, cwd=str(tmp), env={**base_env, **env})
    return Run(kind, r, d, tmp)


def _went_on(r: Run):
    if r.kind == "gsrv":
        assert r.rc == 0 and "HARNESS-END" in r.out, r.text
        assert "(SHA-256 checked)" in r.out and r.went_on, r.text
        assert (r.d / "installed").read_bytes() == RAW
    else:
        assert r.rc == 0, r.text
        assert r.went_on, r.text


def _stopped(r: Run, line: str):
    """Stopped before anything used the installer; for git-server.sh's self-update: this copy
    kept (the update itself had already run)."""
    assert not r.went_on, r.text
    assert line in r.err, r.text
    if r.kind == "gsrv":
        assert r.rc == 0 and "HARNESS-END" in r.out, r.text
        assert "could not be checked or failed its signature check (above): kept v" in r.err, r.text
        assert not (r.d / "installed").exists()
    else:
        assert r.rc == 1, r.text
        assert "pveam" not in r.log and "pct [push]" not in r.log, r.text
    assert "matches its published SHA-256" not in r.out and "(SHA-256 checked)" not in r.out
    assert not r.leftovers(), r.leftovers()


def _plain_sums_call(r: Run, rv: str = REL):
    """With no key pinned, SHA256SUMS is read exactly as v0.181.357 reads it."""
    calls = r.sums_calls()
    assert calls, r.text
    for c in calls:
        assert c == f"curl [-fsSL] [-m] [20] [{SUMS_URL.format(rv=rv)}]", c


# --------------------------------------------------------------------------- no key pinned

@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_with_no_key_pinned_no_signature_is_fetched(tmp_path, keys, kind):
    """No key pinned: SHA256SUMS is read with the same curl call as before, no SHA256SUMS.sig is
    fetched (even when one is published), ssh-keygen never runs, nothing is said about it. A
    RELEASE_SIGNERS or SIGS_FROM in the environment changes nothing."""
    for sums, env in ((sums_for(kind), {}), (sums_for(kind, signed_lines=False), {}),
                      (sums_for(kind), {"RELEASE_SIGNERS": keys.release, "SIGS_FROM": "0.0.1"})):
        r = run(tmp_path, kind, sums=sums, sig=keys.sign(sums), **env)
        _went_on(r)
        assert r.sig_fetches == 0 and "ssh-keygen [" not in r.log, r.text
        _plain_sums_call(r)
        assert "signed" not in r.text and "signature" not in r.text.lower()
        assert not r.leftovers()
    # and an unreadable SHA256SUMS stops as before (no word about a signature)
    r = run(tmp_path, kind, sums=None)
    assert not r.went_on and r.sig_fetches == 0 and "signature" not in r.text.lower(), r.text


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("ending", ["\n", "", "\r\n"])
def test_a_commit_line_last_still_matches_with_no_key_pinned(tmp_path, keys, kind, ending):
    """SHA256SUMS gets a last line `@commit  <40 hex>` (with or without a newline, or CRLF):
    every parser still finds its file's line."""
    sums = sums_for(kind, commit="@commit  " + "a1b2c3d4e5" * 4 + ending)
    r = run(tmp_path, kind, sums=sums)
    _went_on(r)
    if kind != "gsrv":
        assert "matches its published SHA-256" in r.out, r.text
    # and with a key pinned, the signed file with that line passes too
    r = run(tmp_path, kind, text=_pinned(_text(SCRIPTS[kind]), keys.release), sums=sums, sig=keys.sign(sums))
    _went_on(r)
    assert OK_LINE.format(rv=REL) in r.out + r.err, r.text


# --------------------------------------------------------------------------- a key pinned

@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_a_good_signature_passes_with_the_ok_line(tmp_path, keys, kind):
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    sums = sums_for(kind)
    r = run(tmp_path, kind, text=pinned, sums=sums, sig=keys.sign(sums))
    _went_on(r)
    assert OK_LINE.format(rv=REL) in r.out, r.text
    # the signature is fetched once, after SHA256SUMS, and checked before the file's line is used
    assert r.sig_fetches == 1, r.text
    log = r.log
    assert log.index(f"{SUMS_URL.format(rv=REL)}]") < log.index("/SHA256SUMS.sig]") < log.index("ssh-keygen [-Y verify")
    assert "ssh-keygen [-Y verify -f " in log and " -I foundry-release -n foundry-release -s " in log
    out = r.out
    if kind != "gsrv":
        assert out.index(OK_LINE.format(rv=REL)) < out.index("matches its published SHA-256")
    if kind in ("cws", "csl", "cgit"):
        assert log.index("ssh-keygen [-Y verify") < log.index("pveam") < log.index("pct [create]")
    # the pinned read downloads SHA256SUMS to a file (the exact bytes); both downloads capped
    calls = r.sums_calls()
    assert calls and all(" [-o] " in c and " [--max-filesize] [1048576] " in c for c in calls), calls
    sigc = [ln for ln in log.splitlines() if ln.startswith("curl ") and ln.endswith("/SHA256SUMS.sig]")]
    assert sigc and all(" [--max-filesize] [1048576] " in c for c in sigc), sigc
    assert not r.leftovers(), r.leftovers()
    # two signers, one per line: either key counts
    two = _pinned(_text(SCRIPTS[kind]), keys.other + "\n" + keys.release)
    _went_on(run(tmp_path, kind, text=two, sums=sums, sig=keys.sign(sums)))
    _went_on(run(tmp_path, kind, text=two, sums=sums, sig=keys.sign(sums, "other")))
    # a release after SIGS_FROM is checked too
    later = sums_for(kind, rv="0.182.0")
    r = run(tmp_path, kind, text=pinned, rv="0.182.0", sums=later, sig=keys.sign(later))
    _went_on(r)
    assert OK_LINE.format(rv="0.182.0") in r.out


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_a_signed_sums_for_another_release_or_file_stops(tmp_path, keys, kind):
    """The signed text must say `@release  <this release>` and `@file  SHA256SUMS`: another
    release's signed SHA256SUMS (a replay), or another signed file, stops like a bad signature,
    whatever FOUNDRY_ALLOW_UNVERIFIED says."""
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    base = sums_for(kind, signed_lines=False)
    line = "v{rv}'s SHA256SUMS is signed for another release or file".format(rv=REL)
    cases = {
        "another release": base + b"@release  0.181.9401\n@file  SHA256SUMS\n",
        "older release": base + b"@release  0.181.9399\n@file  SHA256SUMS\n",
        "no @release": base + b"@file  SHA256SUMS\n",
        "no @file": base + f"@release  {REL}\n".encode(),
        "another file": base + f"@release  {REL}\n@file  ASSETS.SHA256SUMS\n".encode(),
        "neither": base,
        "two @release lines": base + f"@release  {REL}\n@release  0.181.9401\n@file  SHA256SUMS\n".encode(),
        # the same line twice also stops, as in the router and the ps1 check (code review)
        "the same @release twice": base + f"@release  {REL}\n@release  {REL}\n@file  SHA256SUMS\n".encode(),
        "the same @file twice": base + f"@release  {REL}\n@file  SHA256SUMS\n@file  SHA256SUMS\n".encode(),
        "one space": base + f"@release {REL}\n@file  SHA256SUMS\n".encode(),
        "CRLF": base + f"@release  {REL}\r\n@file  SHA256SUMS\r\n".encode(),
        "a prefix": base + f"@release  {REL}x\n@file  SHA256SUMS\n".encode(),
    }
    for name, served in cases.items():
        for env in ({}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
            r = run(tmp_path, kind, text=pinned, sums=served, sig=keys.sign(served), **env)
            _stopped(r, line)
            assert "ssh-keygen [-Y verify" in r.log and "NOT VERIFIED" not in r.text, (name, r.text)
    # the lines may come in either order, and the file may end without a newline
    ok = base + f"@file  SHA256SUMS\n@release  {REL}".encode()
    r = run(tmp_path, kind, text=pinned, sums=ok, sig=keys.sign(ok))
    _went_on(r)


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_an_unmade_temp_folder_stops_on_the_pinned_path(tmp_path, keys, kind):
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    sums = sums_for(kind)
    r = run(tmp_path, kind, text=pinned, sums=sums, sig=keys.sign(sums), mktemp_fail=True)
    assert "mktemp [-d] failed" in r.log, r.text
    assert "cannot make a temp folder for v" in r.err, r.text
    assert not r.went_on and r.sig_fetches == 0 and "SHA256SUMS]" not in r.log, r.text
    if kind == "gsrv":
        # git-server.sh's self-update runs after Forgejo's own update: it keeps this copy and
        # goes on to its report (code review, v0.181.358)
        assert r.rc == 0 and "kept v" in r.err, r.text
    else:
        assert r.rc == 1, r.text


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_a_tampered_sums_or_another_key_stops_even_with_allow_unverified(tmp_path, keys, kind):
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    sums = sums_for(kind)
    sig = keys.sign(sums)
    line = BAD_SIG.format(rv=REL)
    cases = {
        # another hash for a file than the one signed
        "tampered": (sums.replace(b"1" * 64, b"3" * 64), sig),
        # the same text without its last newline: the exact bytes are checked, not a
        # command substitution's copy (which drops trailing newlines)
        "no trailing newline": (sums.rstrip(b"\n"), sig),
        "another key": (sums, keys.sign(sums, "other")),
        "not a signature": (sums, b"<html>not found</html>\n"),
    }
    for name, (served, s) in cases.items():
        for env in ({}, {"FOUNDRY_ALLOW_UNVERIFIED": "1"}):
            r = run(tmp_path, kind, text=pinned, sums=served, sig=s, **env)
            _stopped(r, line)
            assert "NOT VERIFIED" not in r.text, (name, r.text)


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_a_missing_signature_stops_unless_allow_unverified(tmp_path, keys, kind):
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    sums = sums_for(kind)
    for sig in (None, b""):                   # not published, or an empty file
        r = run(tmp_path, kind, text=pinned, sums=sums, sig=sig)
        _stopped(r, NO_SIG.format(rv=REL))
        assert "FOUNDRY_ALLOW_UNVERIFIED=1" in r.err
        assert "ssh-keygen [-Y verify" not in r.log
    for v in ("yes", "true", "0"):           # only 1 counts
        assert not run(tmp_path, kind, text=pinned, sums=sums, FOUNDRY_ALLOW_UNVERIFIED=v).went_on, v
    r = run(tmp_path, kind, text=pinned, sums=sums, FOUNDRY_ALLOW_UNVERIFIED="1")
    _went_on(r)
    assert NO_SIG_WARN.format(rv=REL) in r.out + r.err, r.text
    assert "FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway on GitHub's TLS alone" in r.out + r.err
    assert not r.leftovers()
    # the published SHA-256 still has to match
    bad = sums.replace(hashlib.sha256(RAW).hexdigest().encode(), b"4" * 64)
    r = run(tmp_path, kind, text=pinned, sums=bad, FOUNDRY_ALLOW_UNVERIFIED="1")
    assert not r.went_on, r.text


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_no_usable_ssh_keygen_stops_unless_allow_unverified(tmp_path, keys, kind):
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    sums = sums_for(kind)
    sig = keys.sign(sums)
    for keygen in ("none", "old"):
        r = run(tmp_path, kind, text=pinned, sums=sums, sig=sig, keygen=keygen)
        _stopped(r, NO_KEYGEN.format(rv=REL))
        assert "OpenSSH 8.1 or newer" in r.err
        if keygen == "old":
            assert "ssh-keygen [-Y verify" not in r.log      # only asked for its usage
        r = run(tmp_path, kind, text=pinned, sums=sums, sig=sig, keygen=keygen, FOUNDRY_ALLOW_UNVERIFIED="1")
        _went_on(r)
        assert NO_KEYGEN_WARN.format(rv=REL) in r.out + r.err, r.text


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_a_release_before_sigs_from_counts_as_not_signed(tmp_path, keys, kind):
    """With a key pinned, a router at a release before SIGS_FROM (a downgrade) has no signed
    SHA256SUMS: it stops (no signature fetched) unless FOUNDRY_ALLOW_UNVERIFIED=1, which warns
    naming the older release. Also when that release has no SHA256SUMS at all (it would
    otherwise fall into "an older release: warn and run")."""
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release)
    for rv in (BEFORE, "0.180.999", "0.181.299"):
        line = (f"v{rv} is older than v{SIGS_FROM}, the first signed release, so its SHA256SUMS is not "
                f"signed: stopped, nothing changed. Use a router at v{SIGS_FROM} or later, or run "
                "unverified with FOUNDRY_ALLOW_UNVERIFIED=1")
        sums = sums_for(kind, rv=rv)
        for served in (sums, None):
            r = run(tmp_path, kind, text=pinned, rv=rv, sums=served, sig=keys.sign(sums))
            _stopped(r, line)
            assert r.sig_fetches == 0 and "ssh-keygen [" not in r.log, r.text
        r = run(tmp_path, kind, text=pinned, rv=rv, sums=sums, FOUNDRY_ALLOW_UNVERIFIED="1")
        _went_on(r)
        warned = r.out + r.err
        assert f"!!! v{rv} is older than v{SIGS_FROM}, the first signed release: its SHA256SUMS is NOT VERIFIED, and" in warned
        assert "FOUNDRY_ALLOW_UNVERIFIED=1 goes on anyway on GitHub's TLS alone" in warned
        assert r.sig_fetches == 0 and not r.leftovers(), r.text
    # with no SHA256SUMS and FOUNDRY_ALLOW_UNVERIFIED=1, the older release's own rules decide
    r = run(tmp_path, kind, text=pinned, rv="0.181.299", sums=None, FOUNDRY_ALLOW_UNVERIFIED="1")
    assert "is older than v" in r.out + r.err, r.text
    if kind == "gsrv":                         # its self-update never runs an unchecked copy
        assert not r.went_on and "kept v" in r.err, r.text
    else:
        _went_on(r)


@needs_bash
@pytest.mark.parametrize("kind", KINDS)
def test_a_signer_with_no_sigs_from_checks_every_release(tmp_path, keys, kind):
    """Fail closed: a key pinned without SIGS_FROM checks every release."""
    pinned = _pinned(_text(SCRIPTS[kind]), keys.release, "")
    for rv in (REL, "0.181.300"):
        sums = sums_for(kind, rv=rv)
        r = run(tmp_path, kind, text=pinned, rv=rv, sums=sums, sig=keys.sign(sums))
        _went_on(r)
        assert OK_LINE.format(rv=rv) in r.out + r.err and r.sig_fetches == 1, r.text
        r = run(tmp_path, kind, text=pinned, rv=rv, sums=sums)
        _stopped(r, NO_SIG.format(rv=rv))


# --------------------------------------------------------------------------- the text

def _block(rel: str) -> str:
    t = _text(rel)
    assert t.count(BLOCK_START) == 1 and t.count(BLOCK_END) == 1, rel
    return t[t.index(BLOCK_START):t.index(BLOCK_END) + len(BLOCK_END)]


def test_the_constants_and_the_function_are_the_same_in_every_script():
    blocks = {k: _block(rel) for k, rel in SCRIPTS.items()}
    first = blocks["ws"]
    for k, b in blocks.items():
        assert b == first, f"{SCRIPTS[k]}'s release signature block differs from install/workstation.sh's"
    lines = first.splitlines()
    assert lines[0].startswith(BLOCK_START) and "the release key (v0.181.365)" in lines[0]
    assert "never taken from the environment" in lines[0]
    assert lines[1] == "RELEASE_SIGNERS=''" and lines[2] == "SIGS_FROM=''"
    assert lines[3].startswith("sums_sig_check() {")
    # the verify call and the allowed-signers line the contract names
    assert ('ssh-keygen -Y verify -f "$d/allowed" -I foundry-release -n foundry-release \\\n'
            '            -s "$d/SHA256SUMS.sig" < "$sums"') in first
    assert "printf 'foundry-release namespaces=\"foundry-release\" %s\\n' \"$line\"" in first
    assert "curl -fsSL -m 20 --max-filesize 1048576 -o \"$d/SHA256SUMS.sig\"" in first
    # review fixes: the signed @release / @file lines, the downgrade stop, a checked mktemp
    assert '[ "$line" = "@release  $rv" ]' in first and '[ "$line" = "@file  SHA256SUMS" ]' in first
    assert "is older than v$SIGS_FROM, the first signed release" in first
    assert 'd=$(mktemp -d) || die ' in first
    for k, rel in SCRIPTS.items():
        t = _text(rel)
        # every mktemp on the pinned path is checked; every pinned SHA256SUMS download is capped
        # (git-server.sh's self-update keeps its copy instead of stopping: code review)
        checked = r"(?:sd|SD)=\$\(mktemp -d\) \|\| sd=\"\"" if k == "gsrv" else \
            r"(?:sd|SD)=\$\(mktemp -d\) \|\| die "
        assert len(re.findall(checked, t)) == 1, rel
        pinned_curls = re.findall(r"curl -fsSL -m 20 [^\n]*-o \"\$(?:sd|SD)/SHA256SUMS\"", t)
        assert len(pinned_curls) == 1 and "--max-filesize 1048576" in pinned_curls[0], rel
    for k, rel in SCRIPTS.items():
        t = _text(rel)
        # set once, in the block; never read from the environment
        assert len(re.findall(r"^RELEASE_SIGNERS=", t, re.M)) == 1, rel
        assert len(re.findall(r"^SIGS_FROM=", t, re.M)) == 1, rel
        assert "${RELEASE_SIGNERS:-" not in t and "${SIGS_FROM:-" not in t, rel
        # defined before it is called, and called on the downloaded file
        assert t.index("sums_sig_check() {") < t.index('( sums_sig_check "'), rel
        assert '/SHA256SUMS" )' in t, rel
        # the shared block uses only helpers every script has
        for h in ("ok", "warn", "die"):
            assert re.search(r"^" + h + r"\(\)\s+\{", t, re.M), (rel, h)


@needs_bash
def test_the_shared_function_returns_at_once_while_nothing_is_pinned(tmp_path):
    """Called directly: no signer, no curl, no output, return 0 (also for a release before
    SIGS_FROM). With a signer and no sums file (SHA256SUMS not read) at or after SIGS_FROM, it
    leaves the decision to the caller's own rules (no curl, return 0)."""
    b = tmp_path / "bin"
    b.mkdir()
    _write(b / "curl", '#!/usr/bin/bash\necho CURL RAN\nexit 0\n')
    blk = _block(SCRIPTS["ws"])
    helpers = "ok() { echo OK; }\nwarn() { echo WARN; }\ndie() { echo DIE; exit 1; }\n"
    signer = "RELEASE_SIGNERS='ssh-ed25519 AAAA'\n"
    for consts, rv in (("", "9.9.9"), ("SIGS_FROM='0.181.1'\n", "9.9.9"), ("SIGS_FROM='0.181.1'\n", "0.0.1"),
                       (signer, "9.9.9"), (signer + "SIGS_FROM='0.181.1'\n", "9.9.9")):
        script = helpers + blk + consts + f'sums_sig_check {rv} /nonexistent; echo "RC=$?"\n'
        r = subprocess.run([BASH, "-c", script], capture_output=True, timeout=60,
                           env={"PATH": _posix(b), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")})
        out = r.stdout.decode("utf-8", "replace")
        assert out == "RC=0\n" and r.stderr == b"", (consts, out, r.stderr)
    # with a signer, a release before SIGS_FROM stops even with no sums file
    script = helpers + blk + signer + "SIGS_FROM='0.181.1'\n" + 'sums_sig_check 0.181.0 /nonexistent; echo "RC=$?"\n'
    r = subprocess.run([BASH, "-c", script], capture_output=True, timeout=60,
                       env={"PATH": _posix(b), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")})
    assert r.stdout.decode("utf-8", "replace") == "DIE\n", r.stdout


# --------------------------------------------------------------------------- the router's release

JUNK = ["x/../../../A/B/C", "0.181.357/../../../A/B/C", "../../evil/repo/v1.2.3", "0.181", "v0.181.357",
        "0.181.357-rc1", "1.2.3.4", "abc", "0.181.357 ", " 0.181.357", "0.181.357%2F..%2Fx",
        "1234567890.1.1", "9" * 60]


@needs_bash
@pytest.mark.parametrize("kind", ["ws", "sh"])
def test_a_router_release_that_is_not_n_n_n_stops_before_any_download(tmp_path, keys, kind):
    """workstation.sh and setup-host.sh read the router's release from /health with -k and put it
    in the download URLs: anything but n.n.n stops before any raw or GitHub download (a traversal
    would fetch another repository's installer and, with no SHA256SUMS there, run it)."""
    sums = sums_for(kind)
    for text in (None, _pinned(_text(SCRIPTS[kind]), keys.release)):
        for junk in JUNK:
            r = run(tmp_path, kind, text=text, health=json.dumps({"version": junk}), sums=sums,
                    FOUNDRY_ALLOW_UNVERIFIED="1")
            assert r.rc == 1 and not r.went_on, (junk, r.text)
            shown = junk[:40]
            assert f"the router's release is not a release number (n.n.n): {shown}" in r.err, (junk, r.err)
            curls = [ln for ln in r.log.splitlines() if ln.startswith("curl ")]
            assert len(curls) == 1 and curls[0].endswith("/health]"), (junk, r.log)
    # what it shows is printable (the scripts read /health with sed: a raw escape byte)
    r = run(tmp_path, kind, health='{"version": "1.2\x1b[31m.3"}', sums=sums)
    assert r.rc == 1 and "\x1b[31m.3" not in r.err and "1.2?[31m.3" in r.err, r.err


def _rel_ge(rel: str) -> str:
    t = _text(rel)
    i = t.index("rel_ge() {")
    return t[i:t.index("\n}\n", i) + 3]


@needs_bash
@pytest.mark.parametrize("rel", [SCRIPTS["ws"], SCRIPTS["sh"], SCRIPTS["cws"], SCRIPTS["csl"]])
def test_rel_ge_stops_on_a_value_that_is_not_n_n_n(rel):
    """It used to read a non-release as "older" (and an older release only warns)."""
    helpers = "ok() { :; }\nwarn() { :; }\ndie() { echo \"DIE: $*\"; exit 1; }\n"
    fn = _rel_ge(rel)
    assert fn == _rel_ge(SCRIPTS["ws"])
    for a, b, want in (("0.181.300", "0.181.300", "GE"), ("0.181.301", "0.181.300", "GE"),
                       ("0.182.0", "0.181.300", "GE"), ("1.0.0", "0.181.300", "GE"),
                       ("0.181.299", "0.181.300", "LT"), ("0.9.999", "0.181.300", "LT"),
                       ("0.181.0300", "0.181.300", "GE")):
        r = subprocess.run([BASH, "-c", helpers + fn + f'if rel_ge {a} {b}; then echo GE; else echo LT; fi'],
                           capture_output=True, timeout=60)
        assert r.stdout.decode().strip() == want, (a, b, r.stdout, r.stderr)
    for junk in ("x/../A", "0.181", "", "v1.2.3", "1.2.3.4", "1.2.3 ", "abc"):
        r = subprocess.run([BASH, "-c", helpers + fn + f'if rel_ge "{junk}" 0.181.300; then echo GE; else echo LT; fi'],
                           capture_output=True, timeout=60)
        out = r.stdout.decode()
        assert r.returncode == 1 and "DIE: the release" in out and "not a release number (n.n.n)" in out, (junk, out)
        assert "GE" not in out and "LT" not in out
