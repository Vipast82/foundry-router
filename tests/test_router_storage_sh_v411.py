"""v0.181.411, install/router-storage.sh: what takes the room on the router's machine.

The shipped script runs in a folder of its own; `docker`, `du`, `df`, systemd and root are stand-ins. The
figures go through the real foundry_router.host_box."""
import os
import re
import sys
import time
from pathlib import Path

import pytest

from foundry_router import host_box
from tests.stand_in import stand_in
from tests.test_installer_sig_sh_r2a_v358 import BASH, _posix, needs_bash

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "router-storage.sh"
pytestmark = needs_bash

DOCKER = r'''#!/bin/bash
echo "docker $*" >> "$S/log"
[ ! -e "$S/no-engine" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
name() { case "$1" in router-a) [ ! -e "$S/no-router" ] ;; meridian) [ ! -e "$S/no-meridian" ] ;; *) false ;; esac; }
case "$1 $2" in
"info ") echo ok ;;
"info -f") echo /var/lib/docker ;;
"system df") [ ! -e "$S/df-fails" ] || { echo "a layer is missing" >&2; exit 1; }
    printf 'Images\t13.5GB\nContainers\t9.9GB\nLocal Volumes\t0B\nBuild Cache\t2.1GB\n' ;;
"ps -a") printf 'router-a\t12MB (virtual 1.2GB)\nmeridian\t9.8GB (virtual 11GB)\n' ;;
"inspect -f")
    name "$4" || { echo "Error: No such object: $4" >&2; exit 1; }
    case "$3" in *Running*) if [ -e "$S/stopped-$4" ]; then echo false; else echo true; fi ;; *Mounts*) cat "$S/mounts" ;; esac ;;
inspect\ *) name "$2" || { echo "Error: No such object: $2" >&2; exit 1; } ;;
"exec -i") shift 6; [ ! -e "$S/router-refuses" ] || { cat > /dev/null; echo "no room" >&2; exit 1; }
    cat > "$S/sent"; exec "$PY" -c "$RUN" "$@" < "$S/sent" ;;
exec\ *) shift; c="$1"; shift; name "$c" || { echo "No such container: $c" >&2; exit 1; }
    if [ "$1" = python ]; then [ ! -e "$S/old-router" ] || exit 1; shift 3; exec "$PY" -c "$RUN" "$@"; fi
    if [ "$1" = sh ]; then                       # its own /tmp, never this machine's
        [ "$2" = -c ] || exit 9; at="$(cd "$S/box" && pwd -P)"; t="${3//\/tmp/$at/tmp}"; shift 3
        PATH="$(cd "$S/small" && pwd -P):$PATH" IN="$c" exec sh -c "$t" "$@"; fi
    export IN="$c"; "$@" ;;
*) echo "the stand-in does not know: $*" >&2; exit 9 ;;
esac
'''
# the du of a small container: -s and -k, and nothing else
DU = r'''#!/bin/bash
echo "du $* (in ${IN:-the machine})" >> "$S/log"
for a in "$@"; do case "$a" in --) ;; --*) echo "du: unrecognized option '$a'" >&2; exit 1 ;; esac; done
for last; do :; done
if [ -n "$IN" ]; then
    [ ! -e "$S/du-silent" ] || exit 0
    [ ! -e "$S/du-missing" ] || { echo 'exec: "du": executable file not found in $PATH' >&2; exit 127; }
    [ ! -e "$S/du-part" ] || { echo "du: /tmp/x: Permission denied" >&2; printf '55\t/tmp\n'; exit 1; }
    [ ! -e "$S/du-gone" ] || { echo "du: /tmp/x: No such file or directory" >&2; printf '8000000\t/tmp\n'; exit 1; }
    printf '8000000\t%s\n' "$last"
else printf '4096\t%s\n' "$last"; fi
'''
DF = r'''#!/bin/bash
[ ! -e "$S/df-odd" ] || { echo "Filesystem 1024-blocks Used Available Capacity Mounted on"; echo "overlay - - - - /"; exit 0; }
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"; echo "/dev/loop0 200000000 150000000 50000000 75% /"
'''


class Box:
    def __init__(self, tmp: Path):
        self.tmp, self.root, self.s, self.bin, self.data = (tmp / x for x in ("tmp", "root", "s", "bin", "data"))
        for d in (self.tmp, self.root / "etc/systemd/system", self.root / "run/systemd/system", self.s, self.bin, self.data,
                  tmp / "login", tmp / "talks"):
            d.mkdir(parents=True)
        self.mounts([(tmp / "login", "/home/m/.config"), (tmp / "talks", "/home/m/.claude")])
        for n, t in (("docker", DOCKER), ("du", DU), ("df", DF),
                     ("id", '#!/bin/sh\n[ "$1" = -u ] || exec /usr/bin/id "$@"\nif [ -e "$S/not-root" ]; then echo 1000; else echo 0; fi\n'),
                     ("systemctl", '#!/bin/sh\necho "systemctl $*" >> "$S/log"\n')):
            stand_in(self.bin / n, t)
        text, n = re.subn(r'^ROOT=""', f'ROOT="{_posix(self.root)}"', SCRIPT.read_text(encoding="utf-8"), flags=re.M)
        assert n == 1
        self.script = tmp / "router-storage.sh"
        stand_in(self.script, text)
        self.config = tmp / "config.yaml"
        self.config.write_text("{}\n")
        self.libdir = self.root / "usr/local/lib/foundry-router-storage"

    def mounts(self, rows):
        (self.s / "mounts").write_bytes("".join(f"{_posix(a) if isinstance(a, Path) else a}\t{b}\n" for a, b in rows).encode())

    def on(self, *flags):
        for f in flags:
            (self.s / f).write_text("")

    def run(self, *args, script=None):
        import subprocess
        env = {**os.environ, "FOUNDRY_CONFIG": str(self.config), "S": _posix(self.s), "PY": _posix(Path(sys.executable)), "TMPDIR": _posix(self.tmp),
               "PYTHONUTF8": "1", "RUN": f"import sys; sys.path.insert(0, {str(ROOT)!r}); from foundry_router import host_box; "
                                         f"sys.exit(host_box.main(sys.argv[1:], {str(self.data)!r}))"}
        env.pop("IN", None)
        # (never this computer's own docker, whatever happens to the path)
        path = (f'b=$(cd "{_posix(self.bin)}" && pwd); export PATH="$b:$PATH"; '
                '[ "$(command -v docker)" = "$b/docker" ] || { echo "not the stand-in" >&2; exit 99; }; exec bash "$@"')
        r = subprocess.run([BASH, "-c", path, "x", _posix(script or self.script), *args], env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=120)
        r.all = r.stdout + r.stderr
        return r

    def log(self):
        f = self.s / "log"
        return f.read_text(encoding="utf-8") if f.exists() else ""

    def files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())

    def says(self):
        s = host_box.status(self.data)
        return {i["label"]: i["bytes"] for i in s["items"]}, {e["label"]: e["error"] for e in s["errors"]}, s


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


A = ("--container", "router-a")


def test_what_it_measures_reaches_the_router(box):
    r = box.run("now", *A)
    assert r.returncode == 0, r.all
    got, bad, s = box.says()
    assert bad == {} and s["state"] == "ok" and abs(s["at"] - time.time()) < 100
    assert got == {
        "Docker images": 13_500_000_000, "Files written inside the containers": 9_900_000_000, "Docker volumes": 0,
        "Docker's build cache": 2_100_000_000, "Container router-a: files written inside it": 12_000_000,
        "Container meridian: files written inside it": 9_800_000_000, "Container meridian: its folder /home/m/.config": 4096 * 1024,
        "Container meridian: its folder /home/m/.claude": 4096 * 1024, "Container meridian: /tmp": 8000000 * 1024}
    assert {d["what"]: d["free"] for d in s["disks"]} == {"root": 50000000 * 1024, "docker": 50000000 * 1024}
    # inside the container: its own user, the plainest du, and nothing through the machine's view of it
    assert "docker exec meridian du -sk /tmp/\n" in box.log() and "/proc" not in box.log()
    assert f"du -sk -- {_posix(box.tmp.parent)}/login/ (in the machine)" in box.log()        # (a link would be followed)
    assert not list(box.tmp.iterdir())                               # its notes are gone again


@pytest.mark.parametrize("flag,what,why", [
    ("du-silent", "Container meridian: /tmp", "answered nothing that is a size"),
    ("du-missing", "Container meridian: /tmp", "executable file not found"),
    ("du-part", "Container meridian: /tmp", "Permission denied"),
    ("df-fails", "Docker's images, volumes and build cache", "a layer is missing"),
    ("df-odd", "The disk of", "answered nothing that is a size"),
    ("stopped-meridian", "Container meridian: /tmp", "is not running"),
    ("no-meridian", "Container meridian", "No such object")])
def test_what_it_cannot_measure_is_said_and_never_zero(box, flag, what, why):
    box.on(flag)
    r = box.run("now", *A)
    assert r.returncode == 0, r.all
    got, bad, _ = box.says()
    hit = [v for k, v in bad.items() if k.startswith(what)]
    assert hit and all(why in v for v in hit), bad
    assert not [k for k in got if k.startswith(what) and what != "Container meridian"]
    assert "could not measure" in r.stderr
    assert got.get("Docker images") or flag == "df-fails"             # the rest is there


def test_a_file_that_went_meanwhile_is_no_error(box):
    box.on("du-gone")
    assert box.run("now", *A).returncode == 0
    got, bad, _ = box.says()
    assert got["Container meridian: /tmp"] == 8000000 * 1024 and bad == {}


def test_a_folder_that_is_not_there(box, tmp_path):
    box.mounts([(tmp_path / "nowhere", "/data"), (tmp_path / "login", "/ok")])
    assert box.run("now", *A).returncode == 0
    got, bad, _ = box.says()
    assert bad == {"Container meridian: /data": "its folder is not there"} and "Container meridian: its folder /ok" in got


def test_setup_twice_and_remove(box):
    before = box.files()
    r = box.run("setup", *A)
    assert r.returncode == 0, r.all
    lib, unit = "usr/local/lib/foundry-router-storage/router-storage.sh", "etc/systemd/system/foundry-router-storage."
    assert box.files() == sorted([lib, unit + "service", unit + "timer"])
    svc = (box.root / (unit + "service")).read_text()
    assert f"ExecStart=/bin/bash {_posix(box.root)}/{lib} now --container router-a --meridian meridian\n" in svc
    assert "Nice=19" in svc and "OnCalendar=" in (box.root / (unit + "timer")).read_text()
    assert box.log().count("daemon-reload") == 1 and "enable -q --now foundry-router-storage.timer" in box.log()
    assert box.says()[2]["state"] == "ok"
    was = {f: (box.root / f).stat().st_mtime_ns for f in box.files()}
    again = box.run("setup", *A)
    assert again.returncode == 0 and "already installed" in again.stdout, again.all
    assert was == {f: (box.root / f).stat().st_mtime_ns for f in box.files()} and box.log().count("daemon-reload") == 1
    # the installed copy does it as well, and an update of it takes its place
    assert box.run("now", *A, script=box.root / lib).returncode == 0
    assert "installed" in box.run("status").stdout
    # the names given the first time stay: for another setup, and for remove
    assert "already installed" in box.run("setup").stdout
    (box.libdir / "router-storage.sh.new").write_text("half of it")
    r = box.run("remove")
    assert r.returncode == 0 and "not set up yet" in r.stdout, r.all
    assert box.files() == before and not box.libdir.exists()
    assert "disable -q --now foundry-router-storage.timer" in box.log()
    assert box.says()[2]["state"] == "none"
    assert box.run("remove", *A).returncode == 0                      # again: nothing to do, and no fault
    assert "not installed" in box.run("status").stdout


def test_setup_says_all_that_is_missing_and_changes_nothing(box):
    before = box.files()
    box.on("not-root", "no-router")
    (box.root / "run/systemd/system").rmdir()
    r = box.run("setup", *A)
    assert r.returncode == 1
    for w in ("run as root", "systemd is not running", "no container named router-a", "Nothing was changed"):
        assert w in r.stderr, r.all
    assert box.files() == before and "systemctl" not in box.log()


@pytest.mark.parametrize("flag,why", [("no-engine", "Docker does not answer"), ("stopped-router-a", "is not running"),
                                      ("old-router", "older than v0.181.414")])
def test_setup_needs_a_router_that_answers(box, flag, why):
    box.on(flag)
    r = box.run("setup", *A)
    assert r.returncode == 1 and why in r.stderr and box.files() == []


def test_a_disk_without_room_installs_nothing_half(box):
    stand_in(box.bin / "cat", '#!/bin/sh\nhead -c 100\necho "cat: write error: No space left on device" >&2; exit 1\n')
    r = box.run("setup", *A)
    assert r.returncode == 1 and "is the disk full" in r.stderr and box.files() == [], r.all


@pytest.mark.skipif(os.name == "nt", reason="the shell of Windows has no limit for a file")
def test_an_answer_without_end_is_an_error(box):
    stand_in(box.bin / "du", '#!/bin/bash\n[ -n "$IN" ] || { echo "5 x"; exit; }\nexec yes "a long line of nothing at all"\n')
    r = box.run("now", *A)
    assert r.returncode == 0, r.all
    assert "Container meridian: /tmp" in box.says()[1]


def test_no_meridian(box):
    box.on("no-meridian")
    r = box.run("setup", *A)
    assert r.returncode == 0 and "Meridian is left out" in r.stderr
    assert "--no-meridian" in (box.root / "etc/systemd/system/foundry-router-storage.service").read_text()
    assert box.says()[1] == {}


def test_a_router_that_takes_nothing_is_an_error(box):
    box.on("router-refuses")
    r = box.run("now", *A)
    assert r.returncode == 1 and "did not take the figures: no room" in r.stderr
    r = box.run("remove", "--container", "router-b")
    assert "could not be told" in r.stderr


@pytest.mark.parametrize("args", [("now", "--container", "a;b"), ("now", "--what"), ("other",), ("now", "--meridian", "../x")])
def test_strange_words_are_refused(box, args):
    assert box.run(*args).returncode == 2 and box.log() == ""


def test_the_file_itself():
    text = SCRIPT.read_text(encoding="utf-8")
    code = "\n".join(x.split(" #")[0] for x in text.splitlines() if not x.startswith("#"))
    assert "sudo" not in code and "prune" not in code and "docker rm" not in code and "docker.sock" not in text
    # the only things it removes are its own
    assert sorted(re.findall(r"\brm -\S+ -- (.*)", code)) == sorted([
        '"${W:?}"\' EXIT', '"${new:?}"; return 1; fi', '"${new:?}"; die "$1 could not be written: is the disk full?"; }',
        '"${TIMER:?}" "${SERVICE:?}" "${LIB:?}" "${STAMP:?}" "${TIMER:?}.new" "${SERVICE:?}.new" "${LIB:?}.new" "${OWED:?}"', '"${OWED:?}"'])
    assert "bash install/router-storage.sh setup" in text
