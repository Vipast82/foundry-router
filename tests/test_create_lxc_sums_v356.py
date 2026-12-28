"""v0.181.356 (sums): the Proxmox create scripts check the installer they download against the
release's SHA256SUMS before the container is made (S3), and the release publishes the lines for
install/slot.ps1 and both create scripts (S1).

install/create-workstation-lxc.sh and contrib/studio-slot/proxmox/create-slot-lxc.sh run here for
real under Git bash, with PATH holding only stand-ins (curl serving the router's /health, the raw
file and SHA256SUMS; pct, pvesh, pveam, pvesm, openssl, ip, id, python3 passed to this Python; stat
answering owner, mode and type for the beside-copy check) and wrappers for the coreutils they use.
Every stand-in call is recorded, so a stop is shown to come before the template and `pct create`.

Fix round 1 (security review Low, pass-1 F7): a copy of the installer beside the script is used
only when it is a root-owned regular file in root-owned folders no other account can write;
otherwise it is ignored, said why, and the release's installer is downloaded and checked."""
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
from tests.stand_in import stand_in as _write

from tests.release_key import unpinned
from tests.stand_in import stand_in as _write

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "client-release.yml"

SCRIPTS = {
    "workstation": ("install/create-workstation-lxc.sh", "install/workstation.sh", "workstation.sh"),
    "slot": ("contrib/studio-slot/proxmox/create-slot-lxc.sh",
             "contrib/studio-slot/proxmox/setup-host.sh", "setup-host.sh"),
}
REL = "0.181.356"
PROXY = ("https://raw.githubusercontent.com/Vipast82/foundry-router/", "https://github.com/"
         "Vipast82/foundry-router/releases/download/")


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
needs_bash = pytest.mark.skipif(not BASH, reason="no GNU bash")


def _posix(p) -> str:
    return str(p).replace("\\", "/")


TOOLS = ("awk", "sort", "tail", "head", "grep", "seq", "cut", "dirname", "cp", "mktemp", "rm",
         "cat", "tr", "nproc", "sha256sum", "cmp")

# STUB_TLS=60: this host does not trust the router's certificate (v0.181.379)
CURL = r'''#!/usr/bin/bash
if [ "$1" = -q ] && [ "${STUB_TLS:-0}" != 0 ]; then
    echo "curl: ($STUB_TLS) SSL certificate problem: self-signed certificate" >&2; echo more >&2; exit "$STUB_TLS"
fi
out=""; url=""
while [ $# -gt 0 ]; do
    case "$1" in
        -o|-*o) out="$2"; shift 2; continue ;;
        -m) shift 2; continue ;;
        -*) ;;
        *) url="$1" ;;
    esac
    shift
done
echo "curl $url" >> "$STUB_LOG"
case "$url" in
    */health) [ -f "$STUB_DIR/health" ] || exit 7; /usr/bin/cat "$STUB_DIR/health" ;;
    https://github.com/Vipast82/foundry-router/releases/download/*/SHA256SUMS)
        [ -f "$STUB_DIR/sums" ] || exit 22; /usr/bin/cat "$STUB_DIR/sums" ;;
    https://raw.githubusercontent.com/Vipast82/foundry-router/*)
        [ -f "$STUB_DIR/raw" ] || exit 22; /usr/bin/cp "$STUB_DIR/raw" "$out" ;;
    *) exit 6 ;;
esac
'''

PCT = r'''#!/usr/bin/bash
_l="pct"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
case "$1" in
    status) exit 2 ;;
    push) /usr/bin/cp "$3" "$STUB_DIR/pushed" ;;
    exec) case " $* " in *" /root/workstation.sh "*|*" /root/setup-host.sh "*)
              /usr/bin/cat > "$STUB_DIR/stdin" ;; esac ;;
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

# v0.181.356 (sums) fix: stat answers by path: the installer beside the script ($STAT_FILE), its
# folder ($STAT_DIR, the run folder) and every folder above ($STAT_UP); "fail" exits 1
STAT = r'''#!/usr/bin/bash
_l="stat"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
p="${@: -1}"
case "$p" in
    */workstation.sh|*/setup-host.sh) a="$STAT_FILE" ;;
    */run) a="$STAT_DIR" ;;
    *) a="$STAT_UP" ;;
esac
[ "$a" = fail ] && exit 1
printf '%s\n' "$a"
'''

OPENSSL = r'''#!/usr/bin/bash
printf -v a ' [%s]' "$@"; echo "openssl$a" >> "$STUB_LOG"      # one write: two of them run in one pipe
/usr/bin/cat > /dev/null
case "$1" in
    s_client) echo "-----BEGIN CERTIFICATE-----" ;;
    x509) echo "sha256 Fingerprint=AB:CD:EF" ;;
esac
'''


class Run:
    def __init__(self, r: subprocess.CompletedProcess, d: Path, tmp: Path):
        self.rc, self.out, self.err, self.d, self.tmp = r.returncode, r.stdout, r.stderr, d, tmp
        self.log = (d / "log").read_text(encoding="utf-8") if (d / "log").exists() else ""

    @property
    def created(self) -> bool:
        return "pct [create]" in self.log

    @property
    def text(self) -> str:
        return self.out + self.err


def _stage(tmp: Path, kind: str, *, beside: bytes | None = None, sha256sum: bool = True,
           stat: bool = False, beside_link: Path | None = None) -> Path:
    script, _repo, base = SCRIPTS[kind]
    d = tmp / "stub"
    b = tmp / "bin"
    for x in (d, b, tmp / "run", tmp / "t"):
        x.mkdir(parents=True, exist_ok=True)
    for t in TOOLS:
        if t == "sha256sum" and not sha256sum:
            continue
        _write(b / t, f'#!/usr/bin/bash\nexec /usr/bin/{t} "$@"\n')
    _write(b / "curl", CURL)
    _write(b / "pct", PCT)
    _write(b / "pveam", PVEAM)
    _write(b / "pvesm", PVESM)
    _write(b / "openssl", OPENSSL)
    if stat:
        _write(b / "stat", STAT)
    _write(b / "pvesh", '#!/usr/bin/bash\necho "pvesh $*" >> "$STUB_LOG"\necho 201\n')
    _write(b / "ip", '#!/usr/bin/bash\necho "default via 192.168.0.1 dev vmbr0"\n')
    _write(b / "id", '#!/usr/bin/bash\necho 0\n')
    _write(b / "sleep", '#!/usr/bin/bash\nexit 0\n')
    _write(b / "python3", f'#!/usr/bin/bash\nexec "{_posix(sys.executable)}" "$@"\n')
    dst = tmp / "run" / Path(script).name
    # with no release key (v0.181.365 pins one: tests/test_release_key_r2b_v364.py)
    _write(dst, unpinned((ROOT / script).read_bytes().decode("utf-8")))
    if beside is not None:
        (tmp / "run" / base).write_bytes(beside)
    if beside_link is not None:
        os.symlink(beside_link, tmp / "run" / base)
    return dst


def _run(tmp: Path, kind: str, *, version: object = REL, raw: bytes | None = b"#!/bin/bash\necho installer\n",
         sums: str | None = None, router: str = "http://192.168.0.10:11435", beside: bytes | None = None,
         sha256sum: bool = True, health: str | None = None, stat: tuple[str, str, str] | None = None,
         beside_link: Path | None = None, **env) -> Run:
    n = 0
    while (tmp / f"r{n}").exists():          # a fresh folder (and log) for each run
        n += 1
    tmp = tmp / f"r{n}"
    script = _stage(tmp, kind, beside=beside, sha256sum=sha256sum, stat=stat is not None,
                    beside_link=beside_link)
    d = tmp / "stub"
    _write(d / "health", health if health is not None else json.dumps({"version": version}))
    if raw is not None:
        (d / "raw").write_bytes(raw)
    if sums is not None:
        _write(d / "sums", sums)
    answers = [""] * 9 + [router, "FNDR-CODE-1234"]
    if router.startswith("https://"):
        answers.append("y")
    args = [BASH, _posix(script)]
    if kind == "slot":                        # sizes every machine meets: no "install anyway?"
        args += ["--min-cores", "1", "--min-ram-gb", "1", "--min-disk-gb", "1",
                 "--host-cores", "0", "--host-ram-gb", "0"]
    base_env = {"PATH": str(tmp / "bin"), "STUB_LOG": _posix(d / "log"), "STUB_DIR": _posix(d),
                "TEMP": str(tmp / "t"), "TMP": str(tmp / "t"), "TMPDIR": _posix(tmp / "t"),
                "LC_ALL": "C",
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PYTHONIOENCODING": "utf-8"}
    if stat is not None:                      # (the file, its folder, every folder above)
        base_env.update(STAT_FILE=stat[0], STAT_DIR=stat[1], STAT_UP=stat[2])
    # bytes: text mode would send CRLF on Windows, and read would keep the CR
    r = subprocess.run(args, input=("\n".join(answers) + "\n").encode("utf-8"), capture_output=True,
                       timeout=120, cwd=str(tmp), env={**base_env, **env})
    r.stdout = r.stdout.decode("utf-8", "replace")
    r.stderr = r.stderr.decode("utf-8", "replace")
    return Run(r, d, tmp)


def _sums(*lines: tuple[str, str]) -> str:
    return "".join(f"{h}  {p}\n" for h, p in lines)


RAW = b"#!/bin/bash\necho installer\n"
GOOD = hashlib.sha256(RAW).hexdigest()


def _no_leftovers(r: Run):
    assert not list((r.tmp / "t").glob("foundry-create.*")), list((r.tmp / "t").iterdir())


# --------------------------------------------------------------------------- S3: end to end

@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_a_matching_installer_is_pushed_and_run(tmp_path, kind):
    _script, repo, base = SCRIPTS[kind]
    sums = _sums(("1" * 64, "install/workstation.ps1"), (GOOD, repo), ("2" * 64, "install/pins.env"))
    r = _run(tmp_path, kind, sums=sums)
    assert r.rc == 0, r.text
    assert f"v{REL}'s {repo} matches its published SHA-256" in r.out
    assert f"curl {PROXY[0]}v{REL}/{repo}" in r.log
    assert f"curl {PROXY[1]}v{REL}/SHA256SUMS" in r.log
    # the check comes before the template and the container
    log = r.log
    assert log.index("SHA256SUMS") < log.index("pveam") < log.index("pct [create]")
    assert (r.d / "pushed").read_bytes() == RAW
    push = re.search(r"pct \[push\] \[201\] \[([^\]]+)\]", log).group(1)
    tmpdir = _posix(r.tmp / "t").split(":", 1)[-1]          # bash shows C:/x as /c/x
    assert re.fullmatch(r".*" + re.escape(tmpdir) + r"/foundry-create\.\w+/" + re.escape(base), push), push
    assert f"pct [push] [201] [" in log and f"/{base}] [/root/{base}]" in log
    assert (r.d / "stdin").read_text(encoding="utf-8").strip() == "FNDR-CODE-1234"
    _no_leftovers(r)


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_a_star_line_and_upper_case_hex_match_and_https_still_asks_for_the_certificate(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    r = _run(tmp_path, kind, sums=f"{GOOD.upper()} *{repo}\r\n", router="https://192.168.0.10:8443", STUB_TLS="60")
    assert r.rc == 0, r.text
    assert "matches its published SHA-256" in r.out
    assert "openssl [s_client]" in r.log and "[--fingerprint] [AB:CD:EF]" in r.log


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_a_mismatch_stops_before_the_container_and_removes_the_file(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    r = _run(tmp_path, kind, sums=_sums(("3" * 64, repo)))
    assert r.rc == 1
    assert f"v{REL}'s {repo} has SHA-256 {GOOD}, not the published {'3' * 64}: stopped, nothing changed" in r.err
    assert not r.created and "pveam" not in r.log and "pct [push]" not in r.log
    _no_leftovers(r)


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_only_the_full_repo_path_counts(tmp_path, kind):
    """A line naming the file by its base name, or under another folder, is no line for it: from
    v0.181.300 on that stops as an unreadable SHA256SUMS."""
    _script, repo, base = SCRIPTS[kind]
    for sums in (_sums((GOOD, base)), _sums((GOOD, "x/" + repo)), _sums((GOOD, repo + ".bak")),
                 _sums((GOOD[:63], repo)), _sums(("g" * 64, repo)), ""):
        r = _run(tmp_path, kind, sums=sums)
        assert r.rc == 1 and not r.created, sums
        assert f"cannot read v{REL}'s SHA256SUMS to check its {repo}: stopped, nothing changed" in r.err


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_an_unreadable_sha256sums_stops_from_0_181_300_on(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    for rel in ("0.181.300", REL, "0.182.0", "1.0.0"):
        r = _run(tmp_path, kind, version=rel)               # no SHA256SUMS served (curl exit 22)
        assert r.rc == 1 and not r.created and "pveam" not in r.log, rel
        assert f"cannot read v{rel}'s SHA256SUMS to check its {repo}" in r.err
        assert "FOUNDRY_SETUP_SHA256=<hex>" in r.err and "FOUNDRY_ALLOW_UNVERIFIED=1" in r.err
    _no_leftovers(r)


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_allow_unverified_lets_an_unreadable_sha256sums_through_loudly(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    r = _run(tmp_path, kind, FOUNDRY_ALLOW_UNVERIFIED="1")
    assert r.rc == 0 and r.created, r.text
    assert f"!!! v{REL}'s {repo} is NOT VERIFIED" in r.out
    # v0.181.365 (R2b): the installer inside the container checks the signature too, so it is told
    assert "[FOUNDRY_ALLOW_UNVERIFIED=1]" in r.log.split("pct [exec]")[-1]
    assert "FOUNDRY_ALLOW_UNVERIFIED" not in _run(tmp_path, kind, sums=_sums((GOOD, repo))).log
    for v in ("yes", "true", "0"):                           # only 1 counts
        assert _run(tmp_path, kind, FOUNDRY_ALLOW_UNVERIFIED=v).rc == 1, v
    # it never lets a mismatch through
    r = _run(tmp_path, kind, sums=_sums(("3" * 64, repo)), FOUNDRY_ALLOW_UNVERIFIED="1")
    assert r.rc == 1 and not r.created


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_foundry_setup_sha256_pins_the_installer(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    r = _run(tmp_path, kind, FOUNDRY_SETUP_SHA256=GOOD.upper())
    assert r.rc == 0 and r.created, r.text
    assert "matches its published SHA-256" in r.out
    assert "SHA256SUMS" not in r.log                         # pinned: no need to read it
    r = _run(tmp_path, kind, sums=_sums((GOOD, repo)), FOUNDRY_SETUP_SHA256="4" * 64)
    assert r.rc == 1 and not r.created and "not the published " + "4" * 64 in r.err


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_an_older_release_warns_and_runs(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    r = _run(tmp_path, kind, version="0.181.299")
    assert r.rc == 0 and r.created, r.text
    assert (f"v0.181.299 publishes no SHA-256 for {repo} (releases before v0.181.300): "
            "running it on GitHub's TLS alone") in r.out
    # an older release that does carry a line is still checked
    r = _run(tmp_path, kind, version="0.181.299", sums=_sums(("5" * 64, repo)))
    assert r.rc == 1 and not r.created


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
@pytest.mark.parametrize("bad", ["1.2.3/../x", "v0.181.356", "0.181.356\nx", "0.181", "", "1.2.3 ",
                                 "1.2.3.4", "../../evil/x", "0.181.356?x=1", 181])
def test_the_routers_release_must_be_a_release_number(tmp_path, kind, bad):
    r = _run(tmp_path, kind, version=bad, sums=_sums((GOOD, SCRIPTS[kind][1])))
    assert r.rc == 1, r.text
    assert "the router's release is not a release number (n.n.n): " in r.err
    assert "raw.githubusercontent" not in r.log and "SHA256SUMS" not in r.log
    assert not r.created and "pveam" not in r.log


@needs_bash
def test_the_shown_release_is_cut_and_printable(tmp_path):
    r = _run(tmp_path, "workstation", version="\x1b[31m" + "x" * 80)
    assert r.rc == 1
    shown = r.err.split("(n.n.n): ", 1)[1].split("\x1b[0m", 1)[0]    # die's own colour ends it
    assert shown == "?[31m" + "x" * 35                                 # 40 characters, no ESC


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_a_failed_download_stops(tmp_path, kind):
    r = _run(tmp_path, kind, raw=None)
    assert r.rc == 1 and not r.created
    assert f"cannot download {SCRIPTS[kind][2]} for v{REL}" in r.err


SAFE = ("0 644 regular file", "0 755 directory", "0 755 directory")
MINE = b"#!/bin/bash\necho my own copy\n"
USING = "the copy beside this script ("
UNCHECKED = "), not checked against SHA256SUMS"


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
@pytest.mark.parametrize("stat", [SAFE, ("0 600 regular file", "0 700 directory", "0 700 directory"),
                                  ("0 755 regular empty file", "0 755 directory", "0 1777 directory"),
                                  ("0 444 regular file", "0 2755 directory", "0 1775 directory")])
def test_a_safe_copy_beside_the_script_is_used_with_a_warning(tmp_path, kind, stat):
    """Root's file in root's folders no other account can write: used as it is, unchecked, and
    said so with a warning (not a green tick). A sticky folder above (/tmp's 1777) is fine."""
    _script, _repo, base = SCRIPTS[kind]
    r = _run(tmp_path, kind, beside=MINE, stat=stat)          # no SHA256SUMS anywhere
    assert r.rc == 0 and r.created, r.text
    assert "raw.githubusercontent" not in r.log and "SHA256SUMS" not in r.log
    line = next(l for l in r.out.splitlines() if USING in l)
    assert "\033[33m!\033[0m using the copy beside this script (" in line, line   # warn, not ok
    assert line.endswith(f"/run/{base}{UNCHECKED}"), line
    assert "\033[32m" not in line and "ignoring" not in r.out
    assert (r.d / "pushed").read_bytes() == MINE
    # the file, its folder and every folder up to / were read, each with owner, mode and type
    stats = re.findall(r"^stat \[-c\] \[%u %a %F\] \[--\] \[([^\]]*)\]$", r.log, re.M)
    assert stats[0].endswith(f"/run/{base}") and stats[1].endswith("/run") and stats[-1] == "/", stats
    assert len(stats) >= 4 and all(stats[i + 1] == (stats[i].rsplit("/", 1)[0] or "/")
                                   for i in range(len(stats) - 1)), stats
    assert r.log.index("stat ") < r.log.index("pct [create]")


UNSAFE = [
    # (file, folder, folders above), the reason shown
    (("1000 644 regular file", "0 755 directory", "0 755 directory"), "is owned by uid 1000, not root"),
    (("0 664 regular file", "0 755 directory", "0 755 directory"), "is writable by group or others (mode 664)"),
    (("0 646 regular file", "0 755 directory", "0 755 directory"), "is writable by group or others (mode 646)"),
    (("0 1666 regular file", "0 755 directory", "0 755 directory"), "is writable by group or others (mode 1666)"),
    (("0 644 regular file", "1000 755 directory", "0 755 directory"), "/run is owned by uid 1000, not root"),
    (("0 644 regular file", "0 775 directory", "0 755 directory"), "/run is writable by group or others (mode 775)"),
    (("0 644 regular file", "0 1777 directory", "0 755 directory"), "/run is writable by group or others (mode 1777)"),
    (("0 644 regular file", "0 757 directory", "0 755 directory"), "/run is writable by group or others (mode 757)"),
    (("0 644 regular file", "0 755 directory", "1000 755 directory"), "is owned by uid 1000, not root"),
    (("0 644 regular file", "0 755 directory", "0 777 directory"), "is writable by group or others (mode 777)"),
    (("0 644 regular file", "0 755 directory", "0 775 directory"), "is writable by group or others (mode 775)"),
    (("0 777 symbolic link", "0 755 directory", "0 755 directory"), "is a symbolic link, not a regular file"),
    (("0 755 directory", "0 755 directory", "0 755 directory"), "is a directory, not a regular file"),
    (("0 644 regular file", "0 777 symbolic link", "0 755 directory"), "/run is a symbolic link, not a folder"),
    (("0 644 regular file", "0 755 directory", "0 755 symbolic link"), "is a symbolic link, not a folder"),
    (("fail", "0 755 directory", "0 755 directory"), "cannot be read"),
    (("0 644 regular file", "fail", "0 755 directory"), "/run cannot be read"),
    (("0 644 regular file", "0 755 directory", "fail"), "cannot be read"),
    (("", "0 755 directory", "0 755 directory"), "cannot be read"),
    (("root 644 regular file", "0 755 directory", "0 755 directory"), "cannot be read"),
    (("0 rw-r--r-- regular file", "0 755 directory", "0 755 directory"), "cannot be read"),
    (("0 99999 regular file", "0 755 directory", "0 755 directory"), "cannot be read"),
    (None, "cannot be read"),                                 # no stat at all
]


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
@pytest.mark.parametrize("stat,why", UNSAFE)
def test_an_unsafe_copy_beside_the_script_is_ignored_and_the_release_checked(tmp_path, kind, stat, why):
    """Another owner, a file or folder another account can write, a link, a stat that fails or
    answers oddly: the copy is ignored (said why), and the release's installer is downloaded and
    checked against SHA256SUMS; a mismatch then stops before the container."""
    _script, repo, base = SCRIPTS[kind]
    r = _run(tmp_path, kind, beside=MINE, stat=stat, sums=_sums((GOOD, repo)))
    assert r.rc == 0 and r.created, r.text
    ign = next(l for l in r.out.splitlines() if "ignoring the copy beside this script: " in l)
    assert "\033[33m!\033[0m" in ign and why in ign, ign
    assert "downloading v" + REL + "'s and checking it" in r.out
    assert USING not in r.out
    assert f"curl {PROXY[0]}v{REL}/{repo}" in r.log and f"curl {PROXY[1]}v{REL}/SHA256SUMS" in r.log
    assert f"v{REL}'s {repo} matches its published SHA-256" in r.out
    assert (r.d / "pushed").read_bytes() == RAW                # the release's, not the copy beside
    # a mismatch stops before the template and the container
    r = _run(tmp_path, kind, beside=MINE, stat=stat, sums=_sums(("3" * 64, repo)))
    assert r.rc == 1 and not r.created and "pveam" not in r.log and "pct [push]" not in r.log
    assert "ignoring the copy beside this script" in r.out
    assert f"not the published {'3' * 64}: stopped, nothing changed" in r.err
    # and an unreadable SHA256SUMS stops too (from v0.181.300 on)
    r = _run(tmp_path, kind, beside=MINE, stat=stat)
    assert r.rc == 1 and not r.created
    assert f"cannot read v{REL}'s SHA256SUMS to check its {repo}" in r.err
    _no_leftovers(r)


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_the_ignored_reason_is_printable(tmp_path, kind):
    """The type stat answers is shown in the reason: control characters there become '?'."""
    r = _run(tmp_path, kind, beside=MINE, stat=("0 644 regular\x1b[31m file", "0 755 directory", "0 755 directory"),
             sums=_sums((GOOD, SCRIPTS[kind][1])))
    assert r.rc == 0, r.text
    ign = next(l for l in r.out.splitlines() if "ignoring the copy beside" in l)
    assert ign.count("\x1b") == 2                              # warn's own colour only
    assert "is a regular?[31m file, not a regular file" in ign


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_a_real_link_beside_the_script_is_ignored(tmp_path, kind):
    """A link is refused by bash's own test before stat is asked (stat would say "safe" here)."""
    _script, repo, base = SCRIPTS[kind]
    target = tmp_path / "elsewhere.sh"
    _write(target, MINE)
    probe = tmp_path / "probe"
    try:
        os.symlink(target, probe)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    seen = subprocess.run([BASH, "-c", f'[ -L "{_posix(probe)}" ]'], env={"MSYS": "winsymlinks:native"})
    if seen.returncode != 0:
        pytest.skip("Git bash does not see this link as a link")
    r = _run(tmp_path, kind, stat=SAFE, sums=_sums((GOOD, repo)), beside_link=target)
    assert r.rc == 0, r.text
    assert f"/run/{base} is a link" in r.out and USING not in r.out
    assert (r.d / "pushed").read_bytes() == RAW


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_no_sha256sum_stops(tmp_path, kind):
    _script, repo, _base = SCRIPTS[kind]
    r = _run(tmp_path, kind, sums=_sums((GOOD, repo)), sha256sum=False)
    assert r.rc == 1 and not r.created
    assert f"cannot check v{REL}'s {repo} against its SHA-256 (no sha256sum)" in r.err


@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_the_release_workflows_own_sums_match_what_the_scripts_check(tmp_path, kind):
    """S1 against S3: the sums job's loop, run here over the committed blobs, writes lines the
    create scripts accept for the committed installer (and refuse for any other bytes)."""
    _script, repo, _base = SCRIPTS[kind]
    git_bash = r"C:\Program Files\Git\bin\bash.exe" if os.path.exists(
        r"C:\Program Files\Git\bin\bash.exe") else BASH
    wf = WF.read_text(encoding="utf-8")
    block = wf[wf.index("  sums:"):wf.index("  windows:")]
    # the run step ends at the next step (v0.181.358: the Sign step follows it)
    start = block.index("run: |\n") + len("run: |\n")
    run = block[start:block.index("\n      - ", start) + 1]
    run = "\n".join(l[10:] for l in run.splitlines())
    out = tmp_path / "dist"
    run = run.replace("dist/", _posix(out) + "/").replace("mkdir -p dist", f'mkdir -p "{_posix(out)}"')
    r = subprocess.run([git_bash, "-c", "set -eo pipefail\n" + run], capture_output=True, text=True,
                       encoding="utf-8", cwd=str(ROOT), timeout=120)
    assert r.returncode == 0, r.stderr
    sums = (out / "SHA256SUMS").read_text(encoding="utf-8")
    # v0.181.358 (R2a): two more paths after these, then the "@commit" line
    paths = [l.split("  ", 1)[1] for l in sums.splitlines() if not l.startswith("@")]
    assert paths[-5:-2] == ["install/slot.ps1", "install/create-workstation-lxc.sh",
                            "contrib/studio-slot/proxmox/create-slot-lxc.sh"]
    assert sums.splitlines()[-1].startswith("@commit  ")
    blob = subprocess.run(["git", "cat-file", "blob", f"HEAD:{repo}"], capture_output=True,
                          cwd=str(ROOT), check=True).stdout
    ok = _run(tmp_path, kind, raw=blob, sums=sums)
    assert ok.rc == 0 and ok.created, ok.text
    bad = _run(tmp_path, kind, raw=blob + b"\n# changed\n", sums=sums)
    assert bad.rc == 1 and not bad.created


# --------------------------------------------------------------------------- S1: the workflow

def _sums_list() -> list[str]:
    wf = WF.read_text(encoding="utf-8")
    block = wf[wf.index("  sums:"):wf.index("  windows:")]
    m = re.search(r"for f in (.*?); do", block, re.S)
    return m.group(1).replace("\\\n", " ").split()


def test_the_sums_list_keeps_its_order_and_ends_with_the_three_new_paths():
    assert _sums_list() == [
        "install/workstation.sh", "install/workstation.ps1", "install/pins.env",
        "install/components.toml", "contrib/studio-slot/proxmox/setup-host.sh",
        "install/git-server.sh", "install/create-git-lxc.sh",
        "install/slot.ps1", "install/create-workstation-lxc.sh",
        "contrib/studio-slot/proxmox/create-slot-lxc.sh",
        # v0.181.358 (R2a): two more at the end, the order kept
        "install/router.sh", "contrib/studio-slot/proxmox/foundry-slot.sh"]
    wf = WF.read_text(encoding="utf-8")
    comment = wf[wf.index("# B11 (v0.181.300)"):wf.index("  sums:")]
    for p in ("install/slot.ps1", "install/create-workstation-lxc.sh",
              "contrib/studio-slot/proxmox/create-slot-lxc.sh"):
        assert p in comment, p
    for p in _sums_list():
        assert (ROOT / p).is_file(), p


INSTALLERS = sorted({*(ROOT / "install").glob("*.sh"), *(ROOT / "install").glob("*.ps1"),
                     *(ROOT / "contrib" / "studio-slot" / "proxmox").glob("*.sh"),
                     *(ROOT / "contrib" / "studio-slot" / "windows").glob("*.ps1")})


def test_every_file_an_installer_checks_or_fetches_from_a_release_is_in_the_sums():
    """Cross-check: every repo path an installer checks against SHA256SUMS by name, and every file
    any installer fetches from a release tag (raw.githubusercontent.com/.../v<release>/<path>),
    has a line (install/slot.ps1 and its pins.env included, which S2 checks)."""
    listed = set(_sums_list())
    checked, fetched = set(), set()
    for f in INSTALLERS:
        t = f.read_text(encoding="utf-8", errors="replace")
        for line in t.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if re.search(r"\b(verify_file|verify_copy|verify_pins|Test-PublishedHash|Test-PublishedPins)\b", line):
                checked |= set(re.findall(r"\b((?:install|contrib)/[\w./-]+\.\w+)", line))
            if "[string]$Path = " in line:
                checked |= set(re.findall(r'"((?:install|contrib)/[\w./-]+)"', line))
        fetched |= set(re.findall(
            r"raw\.githubusercontent\.com/Vipast82/foundry-router/v\$\{?\w+\}?/([\w./-]+\w)", t))
    # names matched by an awk pattern (setup-host.sh, git-server.sh) count by their base name
    for f in INSTALLERS:
        t = f.read_text(encoding="utf-8", errors="replace")
        for name in re.findall(r"\(\^\|\[\*\\/\]\)([\w-]+)\\\.(\w+)\$", t):
            hits = [p for p in listed if p.endswith("/" + name[0] + "." + name[1])]
            assert hits, name
    assert {"install/workstation.sh", "install/workstation.ps1", "install/pins.env",
            "install/slot.ps1", "contrib/studio-slot/proxmox/setup-host.sh",
            "install/git-server.sh"} <= fetched, fetched
    assert {"install/workstation.sh", "contrib/studio-slot/proxmox/setup-host.sh",
            "install/pins.env", "install/workstation.ps1"} <= checked, checked
    assert fetched <= listed, fetched - listed
    assert checked <= listed, checked - listed


def test_every_script_the_router_tells_you_to_download_is_in_the_sums():
    """The commands Access → Machines and the git servers page show (curl -fsSLO / iwr of a
    release's file): a hand-downloaded copy can be checked against the release's SHA256SUMS."""
    listed = set(_sums_list())
    shown = set()
    for src in (ROOT / "foundry_router" / "machines.py", ROOT / "foundry_router" / "git_servers.py"):
        t = src.read_text(encoding="utf-8")
        for var, name in re.findall(r"\{(inst|raw)\}/([\w.-]+)", t):
            shown.add(("install/" if var == "inst" else "contrib/studio-slot/proxmox/") + name)
    m = (ROOT / "foundry_router" / "machines.py").read_text(encoding="utf-8")
    assert 'script = "workstation.ps1" if ws else "slot.ps1"' in m
    shown |= {"install/workstation.ps1", "install/slot.ps1"}
    assert {"install/create-workstation-lxc.sh", "contrib/studio-slot/proxmox/create-slot-lxc.sh",
            "install/create-git-lxc.sh"} <= shown, shown
    assert shown <= listed, shown - listed


# --------------------------------------------------------------------------- the scripts' text

@needs_bash
@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_the_create_scripts_parse_and_keep_lf(kind):
    p = ROOT / SCRIPTS[kind][0]
    r = subprocess.run([BASH, "-n", _posix(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert b"\r\n" not in p.read_bytes()


@pytest.mark.parametrize("kind", sorted(SCRIPTS))
def test_the_create_scripts_follow_setup_hosts_rule(kind):
    t = (ROOT / SCRIPTS[kind][0]).read_text(encoding="utf-8")
    sh = (ROOT / "contrib" / "studio-slot" / "proxmox" / "setup-host.sh").read_text(encoding="utf-8")
    assert "SUMS_FROM=0.181.300" in t
    rel_ge = sh[sh.index("rel_ge() {"):sh.index("\n}\n", sh.index("rel_ge() {")) + 3]
    assert rel_ge in t                                       # the same comparison
    assert "warn() {" in t
    # the version is checked before it goes into any URL, the download before the container
    assert t.index('=~ ^[0-9]+\\.[0-9]+\\.[0-9]+$ ]]') < t.index("raw.githubusercontent.com/Vipast82/foundry-router/v$VERSION")
    assert t.index("verify_copy \"$") < t.index('bold "Debian 13 template"') < t.index("pct create")
    assert "mktemp -d \"${TMPDIR:-/tmp}/foundry-create.XXXXXX\"" in t and "trap 'rm -rf \"$WORK\"' EXIT" in t
    # the copy beside the script: checked before use, never with a green tick, else downloaded
    assert "stat -c '%u %a %F' -- \"$p\"" in t and "pwd -P)\"" in t
    assert t.index("why=$(beside_check \"$BESIDE\"") < t.index('cp "$BESIDE"') < t.index("verify_copy \"$")
    assert not re.search(r'ok "[^"]*beside', t)
