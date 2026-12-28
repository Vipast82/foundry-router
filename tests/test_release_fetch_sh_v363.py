"""v0.181.363 (phase 8 R5b): workstation.sh, setup-host.sh and foundry-slot.sh take Foundry from
the router's release source list.

The scripts run here for real under Git Bash, from their options to the checkouts and slot.env,
with every outside command a recording stand-in (apt-get, docker, systemctl, runuser, chown, curl,
...) and their fixed folders (/srv/studio-slot, /etc/systemd, /usr/local, /home) moved into the
test's folder. Their own Python parts, the block and git are real: git's stand-in writes the
command down and then runs git with https://github.com/ read from the local "GitHub" (its folder:
a dumb web server has no --depth). The router is a server on 127.0.0.1, http or https with a
throwaway certificate."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.client.test_release_source_r4_v361 import BASIC, GH_REPO, LAN_REPO, TOKEN, Web, cert
from tests.release_key import unpinned
from tests.stand_in import stand_in
from tests.test_installer_sig_sh_r2a_v358 import BASH, SSHKG, Keys
from tests.test_release_fetch_v363 import OLD, REL, World, git, make_work, publish, sums
from tests.stand_in import stand_in

ROOT = Path(__file__).resolve().parents[1]
WS = "install/workstation.sh"
SH = "contrib/studio-slot/proxmox/setup-host.sh"
FS = "contrib/studio-slot/proxmox/foundry-slot.sh"
GITHUB = "https://github.com/Vipast82/foundry-router.git"
SLOT_KEY = "fk-slot-" + "k3Y" * 8
pytestmark = pytest.mark.skipif(not BASH or not shutil.which("git"), reason="no Git Bash")

TOOLS = ("awk sed cut mktemp rm cp cat dirname basename tail head sort grep tr mkdir ls touch ln "
         "date env readlink stat mv cmp uname tee").split()
LOGGED = r'''#!/usr/bin/bash
_l="as=${STUB_AS:-root} ${0##*/}"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
'''
STUBS = {
    "curl": "exit 22", "apt-get": "", "chown": "", "usermod": "", "useradd": "", "loginctl": "",
    "hostname": "echo 10.0.0.5", "nproc": "echo 8", "sleep": "",
    "chmod": 'exec /usr/bin/chmod "$@"',
    "dpkg-query": "echo 'install ok installed'",
    "df": "echo H; echo 'x 1 1 104857600 1% /'",
    "systemctl": 'case "$*" in *is-active*) [ -n "${CLIENT_ACTIVE:-}" ] ;; esac',
    "docker": 'case "$*" in *State.Running*) echo "${RUNNING:-false}" ;; esac',
    "id": '[ "$*" = -u ] || { [ "$1" != -u ] || echo 1000; exit 0; }\n'
          '[ "${STUB_AS:-root}" = root ] && echo 0 || echo 1000',
    "getent": '[ -n "${2:-}" ] && echo "$2:x:1000:1000::$STUB_DIR/home/$2:/bin/bash" | /usr/bin/sed "s/C:/\\/c/"',
    "runuser": '[ "$1 $3" = "-u --" ] || exit 9\nexport STUB_AS="$2"; shift 3; exec "$@"',
    "install": r'''dir=0; m=""; a=()
while [ $# -gt 0 ]; do case "$1" in -d) dir=1 ;; -m) m="$2"; shift ;; -o|-g) shift ;; *) a+=("$1") ;; esac; shift; done
if [ "$dir" = 1 ]; then exec /usr/bin/mkdir -p "${a[@]}"; fi
/usr/bin/cp "${a[0]}" "${a[1]}" && { [ -z "$m" ] || /usr/bin/chmod "$m" "${a[1]}"; }''',
    "git": 'exec "$REAL_GIT" -c "url.$GH_URL/.insteadOf=https://github.com/" "$@"',
    "python3": r'''if [ "${1:-} ${2:-}" = "-m venv" ]; then
    /usr/bin/mkdir -p "$3/bin"; /usr/bin/cp "$STUB_DIR/fpy" "$3/bin/python"; /usr/bin/cp "$STUB_DIR/pip" "$3/bin/pip"
    exit 0
fi
PATH="$REAL_GIT_DIR:/usr/bin" exec "$REAL_PY" "$@"''',
}
# the workstation's own Python: foundry_client's commands, answered by the test
FPY = r'''#!/usr/bin/bash
_l="as=${STUB_AS:-root} fpy"; for _a in "$@"; do _l="$_l [$_a]"; done; printf '%s\n' "$_l" >> "$STUB_LOG"
[ "$1" = -c ] && exec "$REAL_PY" "$@"
case "$*" in
    *"workstation fetch --check"*) [ -f "$STUB_DIR/enrolled" ] || exit 3; exec /usr/bin/cat "$STUB_DIR/enrolled" ;;
    *"workstation fetch"*) shift 4; exec "$REAL_PY" "$STUB_DIR/fetch.py" "$@" ;;
    *"workstation apply"*) /usr/bin/cp "$6" "$STUB_DIR/applied.json"; exec /usr/bin/cat "$STUB_DIR/summary" ;;
    *"workstation profile"*) echo '{"written": []}' ;;
    *"workstation move-router"*) echo '{"changed": ["client.toml"], "left": ["/x/other.jsonc"]}' ;;
esac
'''
# `workstation fetch` with the client's own connection (foundry_client.workstation._connect)
FETCH = '''import argparse, json, os, sys
sys.path.insert(0, %r)
from foundry_client.workstation import _connect
p = argparse.ArgumentParser()
for o in ("--out", "--router", "--fingerprint", "--project"):
    p.add_argument(o, default="")
p.add_argument("--repo-key", action="store_true")
a = p.parse_args()
try:
    c = _connect(a.router, a.fingerprint)
except OSError as e:
    sys.exit(f"error: {e}")
c.request("GET", "/v1/foundry/control/workstation-enrollment")
d = json.loads(c.getresponse().read())
d["router"] = a.router
if os.environ.get("NEW_CLIENT"):
    d["tls_pinned"] = a.fingerprint
json.dump(d, open(a.out, "w"))
''' % str(ROOT)
SUMMARY = {"keys_changed": True, "secret_store": "file", "secrets_stored": [], "projects": ["game1"],
           "default_project": "game1", "repo": {"kind": "none", "path": ""}}
IMAGE = {"contrib/studio-slot/Dockerfile": "FROM scratch\n",
         "contrib/studio-slot/proxmox/docker-compose.yml": "services: {}\n",
         "contrib/studio-slot/proxmox/foundry-slot.sh": "#!/bin/bash\nexit 0\n",
         "contrib/studio-slot/proxmox/slot-keys.py": "#!/usr/bin/bash\nexit 0\n",
         "contrib/studio-slot/proxmox/slot-access.py": "# the forced command\n"}


def posix(p) -> str:
    return str(p).replace("\\", "/")


def text_of(path: str, at: str = "") -> str:
    if not at:
        return unpinned((ROOT / path).read_bytes().decode("utf-8"))
    r = subprocess.run(["git", "-C", str(ROOT), "show", f"{at}:{path}"], capture_output=True)
    if r.returncode:
        pytest.skip(f"no {at} in this clone")
    return r.stdout.decode("utf-8")


class Host(World):
    """World (GitHub and the LAN copy) with a router and a machine the scripts run on."""

    def __init__(self, tmp: Path):
        super().__init__(tmp, IMAGE)
        self.rpem, self.rpin = cert(tmp, "router")
        self.http, self.tls = Web(tmp / "rt"), Web(tmp / "rt", self.rpem)
        for w in (self.http, self.tls):
            h = w.srv.RequestHandlerClass

            def do_POST(self, h=h):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                h.do_GET(self)
            h.do_POST = do_POST
        self.old = git(self.work, "rev-parse", f"v{OLD}^{{commit}}")
        self.stub, self.bin, self.root = tmp / "stub", tmp / "bin", tmp / "srv"
        for d in (self.stub, self.bin, self.root, tmp / "local" / "sbin", tmp / "local" / "bin",
                  tmp / "units", self.stub / "home" / "foundry", self.stub / "home" / "studio"):
            d.mkdir(parents=True)
        for t in TOOLS:
            self.put(self.bin / t, f'#!/usr/bin/bash\nexec /usr/bin/{t} "$@"\n')
        self.put(self.bin / "bash", '#!/usr/bin/bash\nexec /usr/bin/bash "$@"\n')
        for name, body in STUBS.items():
            self.put(self.bin / name, LOGGED + body + "\n")
        self.put(self.stub / "fpy", FPY)
        self.put(self.stub / "pip", LOGGED)
        self.put(self.stub / "fetch.py", FETCH)
        self.put(self.stub / "summary", json.dumps(SUMMARY))

    def put(self, p: Path, text: str) -> None:
        stand_in(p, text)

    def answer(self, kind: str, sources, **more) -> None:
        """The router's enrolment and repair answer."""
        d = {"kind": kind, "machine": "m-1", "project": "game1", "router_version": REL,
             "key": SLOT_KEY, "slot": "slot-9", "game": {"clone_url": "", "branch": "main"},
             "settings": {"place_id": 5}, "coding_clients": ["kilo"], **more}
        if sources is not None:
            d["release_sources"] = sources
        for w in (self.http, self.tls):
            for p in ("/v1/foundry/enroll", "/v1/foundry/secrets/enrollment",
                      "/v1/foundry/control/workstation-enrollment"):
                w.files[p] = (200, json.dumps(d).encode())

    def listed(self, doc, status: int = 200) -> None:
        """The router's answer to GET /v1/foundry/release-source."""
        body = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        self.tls.files["/v1/foundry/release-source"] = (status, body)

    def ready_text(self, path: str, at: str, signers: str, since: str) -> str:
        t = text_of(path, at)
        for a, b in (("BASE=/srv/studio-slot", f"BASE={posix(self.root)}"),
                     ("/etc/systemd/system/", posix(self.tmp / "units") + "/"),
                     ("/usr/local/", posix(self.tmp / "local") + "/"),
                     ("/home/$USER_NAME/", posix(self.stub / "home") + "/$USER_NAME/"),
                     ('GITHUB = "https://github.com"', f'GITHUB = "{self.gh.url}"')):
            t = t.replace(a, b)
        if signers:
            assert t.count("\nRELEASE_SIGNERS=''\n") == 1 and t.count("\nSIGS_FROM=''\n") == 1
            t = t.replace("\nRELEASE_SIGNERS=''\n", f"\nRELEASE_SIGNERS='{signers}'\n").replace(
                "\nSIGS_FROM=''\n", f"\nSIGS_FROM='{since}'\n")
            # on Linux the block finds ssh-keygen itself; this PC's Python is Windows', where it
            # takes only a path the installer names
            assert t.count(' SSH_KEYGEN="" ') == 1
            t = t.replace(' SSH_KEYGEN="" ', f' SSH_KEYGEN="{posix(SSHKG)}" ')
        return t

    def sh(self, path: str, *args, at: str = "", code: str = "", signers: str = "",
           since: str = "", **env) -> "Out":
        self.n += 1
        d = self.tmp / f"s{self.n}"
        (d / "t").mkdir(parents=True)
        script = d / Path(path).name
        self.put(script, self.ready_text(path, at, signers, since))
        real = shutil.which("git")
        base = {"PATH": str(self.bin), "STUB_LOG": posix(d / "log"), "STUB_DIR": posix(self.stub),
                "REAL_PY": posix(sys.executable), "REAL_GIT": posix(real),
                "REAL_GIT_DIR": msys(Path(real).parent), "GH_URL": self.gh.root.as_uri(),
                "TEMP": str(d / "t"), "TMP": str(d / "t"), "TMPDIR": posix(d / "t"),
                "LC_ALL": "C", "PYTHONIOENCODING": "utf-8", "GIT_CONFIG_NOSYSTEM": "1",
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "FOUNDRY_SETUP_MATCHED": "1",
                # v0.181.366: the --router these tests give is the operator's (as an installer
                # of v0.181.366 or later says when it hands over)
                "FOUNDRY_ROUTER_FROM": "given",
                "FOUNDRY_SLOT_BASE": posix(self.root),
                # never the caller's: the scripts' own constants count
                "RELEASE_SIGNERS": "ssh-ed25519 FROMENV", "SIGS_FROM": "0.0.1",
                "SSH_KEYGEN": "from-the-environment"}
        before = len(self.gh.seen), len(self.lan.seen), len(self.tls.seen)
        r = subprocess.run([BASH, posix(script), *args], input=(code + "\n").encode(),
                           capture_output=True, timeout=240, cwd=str(d), env={**base, **env})
        return Out(self, d, r, before)

    def stop(self) -> None:
        for w in (self.gh, self.lan, self.http, self.tls):
            w.stop()


def msys(p: Path) -> str:
    s = posix(p)
    return f"/{s[0].lower()}{s[2:]}" if s[1:2] == ":" else s


class Out:
    def __init__(self, h: Host, d: Path, r, before):
        self.h, self.d, self.rc = h, d, r.returncode
        self.out, self.err = (x.decode("utf-8", "replace").replace("\r\n", "\n")
                              for x in (r.stdout, r.stderr))
        self.text = self.out + self.err
        self.log = (d / "log").read_text(encoding="utf-8") if (d / "log").exists() else ""
        self.gh, self.lan, self.tls = (w.seen[n:] for w, n in zip((h.gh, h.lan, h.tls), before))
        # on every path: the keys in no message and no command, the read account's token in no
        # file that stays, and the temp folder empty again
        for secret in (TOKEN, BASIC[6:], SLOT_KEY):
            assert secret not in self.text and secret not in self.log
        for p in h.root.rglob("*"):
            if p.is_file() and p.stat().st_size < 1 << 20:
                assert TOKEN.encode() not in p.read_bytes(), p
        assert not [p.name for p in (d / "t").iterdir()], "left in the temp folder"
        assert "Traceback" not in self.text, self.text

    def plain(self, text: str) -> str:
        """Paths and temp names as one word each."""
        for p in (posix, msys):
            text = text.replace(p(self.h.root), "<root>").replace(p(self.h.tmp), "<tmp>")
        return re.sub(r"(/tmp|<tmp>/s\d+/t)/(foundry-ws|foundry-slot|tmp)\.\w+", "<work>", text)

    def cmds(self, *names) -> list:
        return [ln for ln in self.plain(self.log).splitlines()
                if ln.split(" ")[1] in (names or ("git", "curl"))]

    def block(self) -> list:
        """(account, release, trusted) of each run of the block."""
        found = re.findall(r"^as=(\w+) python3 \[\S*/release-fetch\.py\] \[(\S+)\] "
                           r"\[\S+/release\.git\] \[(\w+)\]$", self.log, re.M)
        assert len(found) == len(re.findall(r"python3 \[\S*/release-fetch", self.log))
        return found

    def ok(self) -> "Out":
        assert self.rc == 0, self.text + self.log
        return self


@pytest.fixture()
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    h.stop()


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    if not SSHKG:
        pytest.skip("no ssh-keygen")
    return Keys(tmp_path_factory.mktemp("k"))


def pin(sha: str) -> str:
    return ":".join(sha.upper()[i:i + 2] for i in range(0, 64, 2))


def snapshot(*repos) -> list:
    out = []
    for r in repos:
        out.append(git(r, "for-each-ref") if r.exists() else None)
        if (r / ".git").exists():
            out += [git(r, "rev-parse", "HEAD"), (r / ".git" / "config").read_text()]
    return out


# ----------------------------------------------------------------------------- workstation.sh

def ws(h: Host, *args, tls: bool = False, fp: str = "", **kw) -> Out:
    game = h.root / "game" / "game1"
    if not game.exists():
        game.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(game)], check=True)
        git(game, "commit", "-q", "--allow-empty", "-m", "g")
    a = ["--router", (h.tls if tls else h.http).url][2 if tls is None else 0:]   # None: not given
    a += ["--root", posix(h.root), "--skip-tools", "--no-studio", "--no-start", *args]
    if "--repair" not in args:
        a.append("--code-stdin")
        kw.setdefault("code", "FNDR-1")
    if tls:
        a += ["--fingerprint", fp or pin(h.rpin)]
    return h.sh(WS, *a, **kw)


def ws_installed(h: Host, tag: str = OLD) -> Path:
    """A workstation already here: its checkout at `tag`, its venv and its enrolment."""
    app = h.root / "app"
    for d in (app, h.root / "venv"):
        wipe(d)
    git(h.work, "clone", "-q", "--branch", f"v{tag}", str(h.work), str(app))
    if tag != REL:
        git(app, "tag", "-d", f"v{REL}")
    git(app, "remote", "set-url", "origin", GITHUB)
    (h.root / "venv" / "bin").mkdir(parents=True)
    shutil.copy(h.stub / "fpy", h.root / "venv" / "bin" / "python")
    shutil.copy(h.stub / "pip", h.root / "venv" / "bin" / "pip")
    h.put(h.stub / "enrolled", json.dumps({"enrolled": True, "projects": ["game1"],
                                           "backend_url": h.http.url}))
    return app


def wipe(p: Path) -> None:
    """Git's object files are read-only, which Windows refuses to delete."""
    def again(fn, path, _e):
        os.chmod(path, 0o700)
        fn(path)
    if p.exists():
        shutil.rmtree(p, onerror=again)


WS_NEW_362 = ["as=foundry git [-c] [advice.detachedHead=false] [clone] [-q] [--branch] [v0.181.9400] "
              f"[--] [{GITHUB}] [<root>/app]",
              "as=foundry git [-C] [<root>/app] [describe] [--tags]",
              "as=foundry git [-C] [<root>/game/game1] [rev-parse] [--abbrev-ref] [HEAD]"]
WS_REPAIR_362 = ["as=foundry git [-C] [<root>/app] [describe] [--tags] [--exact-match]",
                 f"as=foundry git [-C] [<root>/app] [fetch] [-q] [-f] [{GITHUB}] "
                 "[+refs/tags/v0.181.9400:refs/tags/v0.181.9400]",
                 "as=foundry git [-C] [<root>/app] [-c] [advice.detachedHead=false] [checkout] [-q] "
                 "[--force] [v0.181.9400]"] + WS_NEW_362[1:]
# v0.181.366: after the checkout, root reads the release's SHA256SUMS for its own copy (here none
# is published, so root makes none and skips what it would run from it)
ROOT_SUMS = ("as=root curl [-fsSL] [-m] [20] "
             "[https://github.com/Vipast82/foundry-router/releases/download/v0.181.9400/SHA256SUMS]")
WS_NEW = WS_NEW_362[:2] + [ROOT_SUMS] + WS_NEW_362[2:]
WS_REPAIR = WS_REPAIR_362[:4] + [ROOT_SUMS] + WS_REPAIR_362[4:]


ROOT_366 = {"root has no copy of v0.181.9400": 2, "root's record of this machine's router": 1,
            "NOT DONE: root had no checked copy of v0.181.9400": 1}


def same_text(old: tuple, new: tuple, untrusted: bool, ws: bool = False) -> None:
    """(stdout, stderr) as v0.181.362's, but for one note when a LAN copy is named over http, and
    workstation.sh's lines of v0.181.366 (ROOT_366): root has no copy of the release of its own
    (no signed SHA256SUMS is published here), so what root runs is skipped, never taken from the
    checkout; and root keeps its own record of the router it was given."""
    lines = new[0].splitlines(keepends=True)
    notes = [ln for ln in lines if "only GitHub is used" in ln]
    assert len(notes) == untrusted
    root = [ln for ln in lines if any(m in ln for m in ROOT_366)]
    assert {m: sum(m in ln for ln in root) for m in ROOT_366} == (ROOT_366 if ws else dict.fromkeys(ROOT_366, 0)), root
    rest = "".join(ln for ln in lines if ln not in notes and ln not in root)
    if rest != old[0] or new[1] != old[1]:
        import difflib
        raise AssertionError("".join(difflib.unified_diff(old[0].splitlines(True), rest.splitlines(True),
                                                          "v0.181.362", "now"))
                             + "\nstderr:\n" + "".join(difflib.unified_diff(
                                 old[1].splitlines(True), new[1].splitlines(True))))


@pytest.mark.parametrize("sources", ["none", "default", "untrusted"])
@pytest.mark.parametrize("repair", [False, True])
def test_ws_golden_commands_and_text_with_the_default_list(host, repair, sources):
    """The same git and curl commands and the same text as v0.181.362's script."""
    doc = {"none": None, "default": host.doc("github"), "untrusted": host.doc("local", "github")}
    host.answer("workstation", doc[sources])
    got = []
    for at in ("v0.181.362", ""):
        wipe(host.root / "app")
        wipe(host.root / "venv")
        if repair:
            ws_installed(host)
        r = ws(host, *(["--repair"] if repair else []), at=at).ok()
        if at:
            assert r.cmds() == (WS_REPAIR_362 if repair else WS_NEW_362)
        else:
            assert r.cmds() == (WS_REPAIR if repair else WS_NEW)
        assert git(host.root / "app", "rev-parse", "HEAD") == host.commit
        assert git(host.root / "app", "remote", "get-url", "origin") == GITHUB
        assert r.lan == []
        got.append((r.plain(r.out), r.plain(r.err)))
    assert r.block() == [("foundry", REL, "no")]
    same_text(got[0], got[1], sources == "untrusted", ws=True)


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_ws_a_new_install_clones_from_the_checked_folder(host, order):
    host.answer("workstation", host.doc(*order))
    r = ws(host, tls=True).ok()
    assert r.block() == [("foundry", REL, "yes")] and r.lan and r.gh
    assert r.cmds("git") == [WS_NEW_362[0].replace(GITHUB, "<work>/release.git"),
                             f"as=foundry git [-C] [<root>/app] [remote] [set-url] [origin] [{GITHUB}]",
                             *WS_NEW_362[1:]]
    app = host.root / "app"
    assert git(app, "rev-parse", "HEAD") == host.commit
    assert git(app, "describe", "--tags", "--exact-match") == f"v{REL}"
    assert git(app, "remote", "get-url", "origin") == GITHUB            # never the folder
    assert git(app, "rev-parse", "--is-shallow-repository") == "false"
    assert "release.git" not in (app / ".git" / "config").read_text()
    assert not (app / ".git" / "objects" / "info" / "alternates").exists()
    git(app, "fsck", "--full")                   # nothing in it depends on the removed folder


@pytest.mark.parametrize("new_client", ["", "1"])
def test_ws_a_repair_fetches_from_the_checked_folder(host, new_client):
    """With an installed client that writes tls_pinned, and with an older one that does not."""
    app = ws_installed(host)
    host.answer("workstation", host.doc("github", "local"))
    r = ws(host, "--repair", tls=True, NEW_CLIENT=new_client).ok()
    assert r.block() == [("foundry", REL, "yes")]
    assert r.cmds("git") == [ln.replace(GITHUB, "<work>/release.git") for ln in WS_REPAIR_362]
    assert git(app, "rev-parse", "HEAD") == host.commit
    assert git(app, "remote", "get-url", "origin") == GITHUB
    applied = json.loads((host.stub / "applied.json").read_text())
    assert (applied["router"], applied["tls_pinned"]) == (host.tls.url, pin(host.rpin))


def test_ws_tls_pinned_is_this_runs_certificate_and_never_the_answers(host):
    """The enrolment file (`workstation settings` reads it too): the certificate's SHA-256 over
    https, "" over plain http, whatever the router's answer says."""
    def applied():
        return json.loads((host.stub / "applied.json").read_text())["tls_pinned"]
    host.answer("workstation", host.doc("local", "github"), tls_pinned="AB" * 32)
    r = ws(host).ok()
    assert applied() == "" and r.block() == [("foundry", REL, "no")] and r.lan == []
    wipe(host.root / "app")
    ws(host, tls=True, fp=host.rpin).ok()        # given without colons: kept in one form
    assert applied() == pin(host.rpin)
    ws_installed(host)
    r = ws(host, "--repair").ok()                # an older client hands the answer on as it came
    assert applied() == "" and r.block() == [("foundry", REL, "no")] and r.lan == []
    ws_installed(host)
    r = ws(host, "--repair", tls=True, fp=host.rpin).ok()
    assert applied() == pin(host.rpin) and r.block() == [("foundry", REL, "yes")]


@pytest.mark.parametrize("known", [True, False])
def test_ws_a_repair_with_no_address_uses_the_pinned_https_one_it_knows(host, known):
    ws_installed(host)
    host.answer("workstation", host.doc("github", "local"))
    if known:                                    # `fetch --check` names it only while it answers
        host.put(host.stub / "enrolled", json.dumps({
            "enrolled": True, "projects": ["game1"], "backend_url": host.http.url,
            "router_https": host.tls.url, "router_fingerprint": host.rpin}))
    r = ws(host, "--repair", tls=None).ok()
    assert r.block() == [("foundry", REL, "yes" if known else "no")]
    applied = json.loads((host.stub / "applied.json").read_text())
    assert applied["router"] == (host.tls if known else host.http).url
    assert applied["tls_pinned"] == (pin(host.rpin) if known else "")


def test_ws_the_routers_own_installer_gets_the_stored_address_and_its_pin(host):
    """This copy is not the router's release: the repair goes on in the router's copy, which
    cannot read the stored certificate again once it is given an address."""
    ws_installed(host)
    host.put(host.stub / "enrolled", json.dumps({
        "enrolled": True, "projects": ["game1"], "backend_url": host.http.url,
        "router_https": host.tls.url, "router_fingerprint": host.rpin}))
    host.put(host.stub / "router-copy.sh", '#!/usr/bin/bash\necho "copy: $*"\n')
    host.put(host.bin / "curl", LOGGED + r"""
out=""; for a in "$@"; do [ "$out" = next ] && out="$a"; case "$a" in -*o) out=next ;; esac; done
case "$*" in
    */health*) echo '{"version": "0.181.9400"}' ;;
    */install/workstation.sh*) /usr/bin/cp "$STUB_DIR/router-copy.sh" "$out" ;;
    *) exit 22 ;;
esac
""")
    r = ws(host, "--repair", tls=None, FOUNDRY_SETUP_MATCHED="", FOUNDRY_ALLOW_UNVERIFIED="1").ok()
    assert re.search(rf"copy: .*--repair --router {re.escape(host.tls.url)} --fingerprint {host.rpin}$",
                     r.out, re.M), r.text


def test_ws_a_fingerprint_over_http_is_said_to_count_for_nothing(host):
    host.answer("workstation", host.doc("github"))
    r = ws(host, "--fingerprint", "AB" * 32).ok()
    assert "--fingerprint counts only with the router's https address" in r.text
    wipe(host.root / "app")
    assert "counts only" not in ws(host, tls=True).ok().text


@pytest.mark.parametrize("sources,client,says", [
    ("both", "old", True), ("both", "new", False), ("github", "old", False)])
def test_ws_a_running_client_too_old_to_keep_the_address_is_said(host, sources, client, says):
    ws_installed(host)
    host.answer("workstation", host.doc(*(("github", "local") if sources == "both" else ("github",))))
    if client == "new":
        host.put(host.stub / "summary", json.dumps({**SUMMARY, "router_https": host.tls.url}))
    r = ws(host, "--repair", tls=True, CLIENT_ACTIVE="1").ok()
    assert ("cannot keep the router's https address" in r.text) is says


def test_ws_another_router_certificate_stops_before_the_list(host):
    host.answer("workstation", host.doc("local", "github"))
    for args in ((), ("--repair",)):
        if args:
            ws_installed(host)
        r = ws(host, *args, tls=True, fp="AB" * 32)
        assert r.rc == 1 and r.block() == [] and r.cmds("git") == []


def test_ws_no_block_when_nothing_is_fetched(host):
    """At the release already, or a running client that updates itself: today's commands."""
    host.answer("workstation", host.doc("local", "github"))
    ws_installed(host, REL)
    r = ws(host, "--repair", tls=True).ok()
    assert r.block() == [] and r.lan == [] and r.gh == []
    assert r.cmds() == [WS_REPAIR[0], *WS_NEW[1:]] and "already" in r.out
    ws_installed(host)
    r = ws(host, "--repair", tls=True, CLIENT_ACTIVE="1").ok()
    assert r.block() == [] and r.lan == [] and r.gh == []
    assert r.cmds() == [WS_REPAIR[0], *WS_NEW[1:]] and "at the next gap" in r.out


@pytest.mark.parametrize("repair", [False, True])
def test_ws_a_fork_given_by_hand_wins_over_the_list(host, repair):
    fork = posix(host.gh.root / f"{GH_REPO}.git")
    if repair:
        ws_installed(host)
    host.answer("workstation", host.doc("local", "github"))
    r = ws(host, *(["--repair"] if repair else []), tls=True, FOUNDRY_REPO=fork).ok()
    assert r.block() == [] and r.lan == []
    assert any(f"[{r.plain(fork)}]" in ln for ln in r.cmds("git"))
    assert git(host.root / "app", "remote", "get-url", "origin") == (GITHUB if repair else fork)


STOPS = {"commits": "name different commits", "certificate": "is not the pinned one",
         "nothing": "from any source", "lan alone": "counts alone only with a signature"}


def make_stop(h: Host, case: str) -> None:
    if case == "commits":
        git(h.work, "tag", "-f", f"v{REL}", "main")
        publish(h.work, h.lan, LAN_REPO)
    elif case == "certificate":
        h.lan.use(cert(h.tmp, "other")[0])
    else:
        h.gh.fail = 503
        h.lan.fail = 503 if case == "nothing" else 0


@pytest.mark.parametrize("case", sorted(STOPS))
@pytest.mark.parametrize("repair", [False, True])
def test_ws_a_stop_changes_nothing(host, case, repair):
    host.answer("workstation", host.doc("github", "local"))
    app = ws_installed(host) if repair else host.root / "app"
    was = snapshot(app)
    make_stop(host, case)
    r = ws(host, *(["--repair"] if repair else []), tls=True)
    assert r.rc == 1 and STOPS[case] in r.err
    assert r.err.rstrip().endswith("stopped, nothing changed")
    assert snapshot(app) == was and app.exists() == repair
    assert not any("[clone]" in c or "[fetch]" in c or "[checkout]" in c for c in r.cmds("git"))
    assert "[apply]" not in r.log and "pip [" not in r.log
    assert ("make a New code" in r.out) is (not repair)


# ----------------------------------------------------------------------------- the signers

@pytest.mark.parametrize("script", ["ws", "sh", "fs"])
def test_the_scripts_own_signers_reach_the_block(host, keys, script):
    """GitHub away: the LAN copy alone is taken with a signature by the key the SCRIPT names. The
    environment's RELEASE_SIGNERS, SIGS_FROM and SSH_KEYGEN (set in every run here) never count."""
    def run(**kw) -> Out:
        return ws(host, tls=True, **kw) if script == "ws" else \
            sh(host, tls=True, **kw) if script == "sh" else fs(host, **kw)
    host.answer("workstation" if script == "ws" else "slot", host.doc("github", "local"))
    host.listed(host.doc("github", "local"))
    if script == "fs":
        slot_env(host)
    host.gh.fail = 503
    host.sign(host.lan, keys, sums(host.commit))
    r = run()                                    # no key in the script
    assert r.rc == 1 and "does not know yet" in r.err
    r = run(signers=keys.other)
    assert r.rc == 1 and "is not signed by the release key" in r.err
    r = run(signers=f"{keys.other}\n{keys.release}", since=REL)
    assert r.rc == (3 if script == "fs" else 0), r.text
    assert "signed by the release key" in r.out and r.lan


WEB = '''out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift ;; -m|--max-filesize) shift ;; -*) ;; *) url="$1" ;; esac; shift; done
case "$url" in */health) f=health ;; */SHA256SUMS) f=SUMS ;; */SHA256SUMS.sig) f=SIG ;; *) exit 22 ;; esac
[ -f "$STUB_DIR/$f" ] || exit 22
if [ -n "$out" ]; then exec /usr/bin/cp "$STUB_DIR/$f" "$out"; fi
exec /usr/bin/cat "$STUB_DIR/$f"
'''


@pytest.mark.parametrize("script", ["ws", "sh"])
def test_a_release_that_is_not_signed_stops_before_the_code_is_used(host, keys, script):
    """v0.181.365 (R2b): the code works once, and the release's own check comes after the
    enrolment. A release that is still being built, or that nobody signed, must not cost it."""
    host.put(host.bin / "curl", LOGGED + WEB)
    host.put(host.bin / "ssh-keygen", f'#!/usr/bin/bash\nexec "{posix(SSHKG)}" "$@"\n')
    host.put(host.bin / "sha256sum", '#!/usr/bin/bash\nexec /usr/bin/sha256sum "$@"\n')
    host.answer("workstation" if script == "ws" else "slot", host.doc("github"))
    body = ("\n".join(sums(host.commit)) + "\n").encode()
    files = {"health": json.dumps({"version": REL}).encode(), "SUMS": body, "SIG": keys.sign(body)}
    host.sign(host.gh, keys, sums(host.commit))                  # for the release's own check after it

    def go(signers: str = keys.release, env=None, **change):
        for k, v in {**files, **change}.items():
            (host.stub / k).unlink(missing_ok=True)
            if v is not None:
                (host.stub / k).write_bytes(v)
        n = len(host.http.seen)
        r = (ws if script == "ws" else sh)(host, signers=signers, since=REL, **(env or {}))
        used = [p for p, _ in host.http.seen[n:] if p == "/v1/foundry/enroll"]
        if not used:
            assert r.rc == 1 and "the code is not used, run this again with it later" in r.err, r.text
        return bool(used), r
    for change, says in (({"SIG": None}, "is not signed, or its signature could not be read"),
                         ({"SIG": None, "SUMS": None}, "cannot read v"),
                         ({"SIG": keys.sign(body, "other")}, "is not signed by the release key"),
                         ({"SUMS": body + b"x"}, "is not signed by the release key")):
        used, r = go(**change)
        assert not used and says in r.text, r.text
    used, r = go(env={"FOUNDRY_ALLOW_UNVERIFIED": "1"}, SIG=keys.sign(body, "other"))
    assert not used                                              # a wrong signature: never
    for change in ({"SIG": None}, {"SIG": None, "SUMS": None}):  # by hand, loudly
        used, r = go(env={"FOUNDRY_ALLOW_UNVERIFIED": "1"}, **change)
        assert used and r.rc == 0, r.text                        # the release's own check follows
        assert ("NOT VERIFIED" in r.out.replace("root's own copy of v0.181.9400 is NOT VERIFIED", "")) \
            is ("SUMS" not in change), r.text
        # v0.181.366: root's own copy says so too when no SHA256SUMS names its commit
        assert ("root's own copy of v0.181.9400 is NOT VERIFIED" in r.out) is (script == "ws" and "SUMS" in change), r.text
    used, r = go()
    assert used and r.rc == 0, r.text + r.log
    # no release from the router: the enrolment itself says why; no key in the script: nothing is read
    assert go(health=None)[0]
    used, r = go(signers="", SIG=None, SUMS=None)
    # (v0.181.366: workstation.sh still reads SHA256SUMS for root's own copy, after the enrolment)
    assert used and r.rc == 0 and ("SHA256SUMS" if script == "sh" else "SHA256SUMS.sig") not in r.log, r.text


# ----------------------------------------------------------------------------- setup-host.sh

def sh(h: Host, *args, tls: bool = False, **kw) -> Out:
    a = ["--no-build", "--router", (h.tls if tls else h.http).url, *args]
    if "--repair" not in args:
        a.append("--code-stdin")
        kw.setdefault("code", "FNDR-1")
    if tls:
        a += ["--fingerprint", pin(h.rpin)]
    return h.sh(SH, *a, **kw)


def env_of(h: Host) -> dict:
    return dict(ln.split("=", 1) for ln in (h.root / "slot.env").read_text(
        encoding="utf-8").splitlines() if "=" in ln and not ln.startswith("#"))


def slot_env(h: Host, url: str = "", fp: str | None = None, key: bool = True, **more) -> None:
    v = {"FOUNDRY_SLOT": "slot-9", "FOUNDRY_URL": url or h.tls.url, "FOUNDRY_PROJECT": "game1",
         "FOUNDRY_TLS_FINGERPRINT": pin(h.rpin) if fp is None else fp, "SLOT_CONTAINER": "studio-slot",
         "FOUNDRY_REPO": GITHUB, **more}
    h.put(h.root / "slot.env", "".join(f"{k}={x}\n" for k, x in v.items()))
    if key:
        (h.root / "slot-key").mkdir(exist_ok=True)
        h.put(h.root / "slot-key" / "slot-key.txt", SLOT_KEY + "\n")


ENDS = "as=studio git [-C] [game1.git] [config] [receive.shallowUpdate] [true]"      # since v0.181.379


def git_lines(state: str) -> list:
    """setup-host.sh's git commands of v0.181.362, for a new slot, a repair and a running one."""
    s, tag = "as=studio git ", "[+refs/tags/v0.181.9400:refs/tags/v0.181.9400]"
    out = []
    if state == "new":
        out += [s + "[init] [-q] [--bare] [-b] [master] [game1.git]",
                s + "[init] [-q] [--bare] [-b] [deploy] [foundry.git]",
                s + "[-c] [advice.detachedHead=false] [clone] [-q] [--branch] [v0.181.9400] "
                    f"[{GITHUB}] [foundry]"]
    elif state == "repair":
        out += [s + f"[-C] [foundry] [fetch] [-q] [{GITHUB}] {tag}",
                s + "[-C] [foundry] [-c] [advice.detachedHead=false] [checkout] [-q] [--force] "
                    "[v0.181.9400]"]
    if state != "running":
        out += [s + "[-C] [foundry] [push] [-q] [--force] [<root>/foundry.git] "
                    "[HEAD:refs/heads/deploy]",
                s + "[-C] [foundry] [remote] [set-url] [origin] [<root>/foundry.git]"]
    out += [s + "[-C] [foundry] [describe] [--tags] [--always]"] * (2 if state == "running" else 1)
    if state == "new":
        out.append(s + "[init] [-q] [<root>/image-src]")
    return out + [s + f"[-C] [<root>/image-src] [fetch] [-q] [--depth] [1] [{GITHUB}] {tag}",
                  s + "[-C] [<root>/image-src] [-c] [advice.detachedHead=false] [checkout] [-q] "
                      "[--force] [v0.181.9400]"]


SLOT_REPOS = ("foundry", "foundry.git", "game1.git", "image-src")


def slot_at(h: Host, state: str, tls: bool = False) -> dict:
    """The host in this state (a slot at the older release, installed by the script itself), and
    the options and environment of the next run."""
    for p in SLOT_REPOS + ("slot-key",):
        wipe(h.root / p)
    (h.root / "slot.env").unlink(missing_ok=True)
    if state != "new":
        h.answer("slot", None, router_version=OLD)
        sh(h, tls=tls).ok()
    return {"RUNNING": "true" if state == "running" else "false"}


def again(state: str) -> list:
    return [] if state == "new" else ["--repair"]


@pytest.mark.parametrize("sources", ["none", "default", "untrusted"])
@pytest.mark.parametrize("state", ["new", "repair", "running"])
def test_sh_golden_commands_text_and_slot_env_with_the_default_list(host, state, sources):
    doc = {"none": None, "default": host.doc("github"), "untrusted": host.doc("local", "github")}
    got = []
    for at in ("v0.181.362", ""):
        env = slot_at(host, state)
        host.answer("slot", doc[sources])
        r = sh(host, *again(state), at=at, **env).ok()
        assert [x for x in r.cmds() if x != ENDS] == git_lines(state) and r.lan == []
        assert (ENDS in r.cmds()) is (at == "")
        assert env_of(host)["FOUNDRY_REPO"] == GITHUB
        assert git(host.root / "image-src", "rev-parse", "HEAD") == host.commit
        got.append((r.plain(r.out), r.plain(r.err), env_of(host)))
    assert r.block() == [("studio", REL, "no")]
    same_text(got[0][:2], got[1][:2], sources == "untrusted")
    # a slot that has an image keeps its name until foundry-slot update (a stand-in here) built one
    kept = {} if state == "new" else {"SLOT_IMAGE_TAG": f"v{OLD}", "SLOT_IMAGE_RELEASE": OLD}
    assert got[1][2] == {**got[0][2], **kept}


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_sh_both_checkouts_come_from_the_checked_folder(host, order):
    host.answer("slot", host.doc(*order))
    r = sh(host, tls=True).ok()
    assert r.block() == [("studio", REL, "yes")]                  # one run serves both
    assert [x for x in r.cmds("git") if x != ENDS] == [x.replace(GITHUB, "<work>/rel/release.git") for x in git_lines("new")]
    for repo in ("foundry", "image-src"):
        assert git(host.root / repo, "rev-parse", "HEAD") == host.commit
        assert "release.git" not in (host.root / repo / ".git" / "config").read_text()
        git(host.root / repo, "fsck", "--full")
    assert git(host.root / "foundry", "remote", "get-url", "origin") == posix(host.root) + "/foundry.git"
    assert git(host.root / "foundry", "rev-parse", "--is-shallow-repository") == "false"
    assert git(host.root / "foundry.git", "rev-parse", "deploy") == host.commit
    assert git(host.root / "image-src", "rev-list", "--count", "HEAD") == "1"       # --depth 1
    e = env_of(host)
    assert e["FOUNDRY_REPO"] == GITHUB and "release.git" not in " ".join(e.values())
    assert e["FOUNDRY_TLS_FINGERPRINT"] == pin(host.rpin)
    # the studio user may pass through the folder; the script with the calls and the answer in
    # it stay root's (mode 600)
    ch = r.cmds("chmod")
    assert ch.index("as=root chmod [600] [<work>/installer-api.py]") \
        < ch.index("as=root chmod [711] [<work>]")


def test_sh_a_later_repair_reads_the_list_though_slot_env_keeps_github(host):
    """slot.env's FOUNDRY_REPO is GitHub's default: it must not read as a choice made by hand."""
    env = slot_at(host, "repair", tls=True)
    assert env_of(host)["FOUNDRY_REPO"] == GITHUB
    host.answer("slot", host.doc("github", "local"))
    r = sh(host, "--repair", tls=True, **env).ok()
    assert r.block() == [("studio", REL, "yes")] and r.lan
    assert [x for x in r.cmds("git") if x != ENDS] == [x.replace(GITHUB, "<work>/rel/release.git") for x in git_lines("repair")]
    for repo in ("foundry", "image-src"):
        assert git(host.root / repo, "rev-parse", "HEAD") == host.commit
    assert env_of(host)["FOUNDRY_REPO"] == GITHUB


def test_sh_a_fork_wins_given_or_kept(host):
    fork = posix(host.gh.root / f"{GH_REPO}.git")
    host.answer("slot", host.doc("github", "local"))
    r = sh(host, tls=True, FOUNDRY_REPO=fork).ok()
    assert r.block() == [] and r.lan == [] and env_of(host)["FOUNDRY_REPO"] == fork
    r = sh(host, "--repair", tls=True).ok()
    assert r.block() == [] and r.lan == [] and env_of(host)["FOUNDRY_REPO"] == fork
    assert f"Foundry comes from {fork} (kept in slot.env)" in r.out


@pytest.mark.parametrize("case", sorted(STOPS))
@pytest.mark.parametrize("state", ["new", "repair", "running"])
def test_sh_a_stop_changes_nothing(host, case, state):
    env = slot_at(host, state, tls=True)
    repos, conf = [host.root / p for p in SLOT_REPOS], host.root / "slot.env"
    was = snapshot(*repos), conf.read_bytes() if conf.exists() else b""
    host.answer("slot", host.doc("github", "local"))
    make_stop(host, case)
    r = sh(host, *again(state), tls=True, **env)
    assert r.rc == 1 and STOPS[case] in r.err
    assert r.err.rstrip().endswith("stopped, nothing changed")
    assert (snapshot(*repos), conf.read_bytes() if conf.exists() else b"") == was
    assert r.cmds("git") == [] and "docker" not in r.log.split("/release-fetch.py")[-1]
    assert ("make a New code" in r.out) is (state == "new")


# ----------------------------------------------------------------------------- foundry-slot.sh

def fs(h: Host, *args, rel: str = REL, **kw) -> Out:
    return h.sh(FS, "update", "--version", rel, "--no-switch", "--min-free-gb", "0", *args, **kw)


def fs_lines(new: bool = True) -> list:
    s, src = "as=studio git ", "[-C] [<root>/image-src] "
    return ([s + "[init] [-q] [<root>/image-src]"] if new else []) + [
        s + src + f"[fetch] [-q] [--depth] [1] [{GITHUB}] [+refs/tags/v0.181.9400:refs/tags/v0.181.9400]",
        s + src + "[-c] [advice.detachedHead=false] [checkout] [-q] [--force] [v0.181.9400]"]


def built(h: Host, r: Out) -> Out:
    assert r.rc == 3, r.text + r.log             # 3: built, waiting for the next idle
    assert git(h.root / "image-src", "rev-parse", "HEAD") == h.commit
    assert env_of(h)["SLOT_IMAGE_TAG"] == f"v{REL}" and env_of(h)["FOUNDRY_REPO"] == GITHUB
    return r


@pytest.mark.parametrize("case", ["http", "no fingerprint", "404", "default", "no FOUNDRY_REPO"])
def test_fs_golden_commands_and_text(host, case):
    slot_env(host, url=host.http.url if case == "http" else "",
             fp="" if case == "no fingerprint" else None)
    if case == "no FOUNDRY_REPO":
        p = host.root / "slot.env"
        host.put(p, p.read_text().replace(f"FOUNDRY_REPO={GITHUB}\n", ""))
    if case in ("default", "no FOUNDRY_REPO"):
        host.listed(host.doc("github"))
    got = []
    for at in ("v0.181.362", ""):
        wipe(host.root / "image-src")
        r = fs(host, at=at)
        assert r.rc == 3 and r.cmds() == fs_lines() and r.lan == []
        assert git(host.root / "image-src", "rev-parse", "HEAD") == host.commit
        got.append((r.plain(r.out), r.plain(r.err)))
    if case == "no fingerprint":              # v0.181.379: the normal check, which this one fails
        said = got[1][1].splitlines()
        assert [x for x in said if "could not be read" in x and "certificate" in x]
        got[1] = (got[1][0], "".join(x + "\n" for x in said if "could not be read" not in x))
    assert got[0] == got[1]
    asked = [p for p, _h in r.tls]
    assert asked == ([] if case in ("http", "no fingerprint") else ["/v1/foundry/release-source"])
    assert r.block() == [("studio", REL, "yes" if asked and case != "404" else "no")]


@pytest.mark.parametrize("order", [("github", "local"), ("local", "github")])
def test_fs_update_reads_the_list_with_the_slots_key(host, order):
    slot_env(host)
    host.listed(host.doc(*order))
    r = built(host, fs(host))
    assert r.block() == [("studio", REL, "yes")] and r.lan and r.gh
    assert [(p, h.get("Authorization")) for p, h in r.tls] == [
        ("/v1/foundry/release-source", "Bearer " + SLOT_KEY)]
    assert r.cmds("git") == [ln.replace(GITHUB, "<work>/release.git") for ln in fs_lines()]
    assert git(host.root / "image-src", "rev-list", "--count", "HEAD") == "1"       # --depth 1
    assert "release.git" not in (host.root / "image-src" / ".git" / "config").read_text()
    git(host.root / "image-src", "fsck", "--full")
    # started as root, all of it runs as the studio user, which owns the key file
    assert {ln.split()[0] for ln in r.cmds("git", "python3", "docker")} == {"as=studio"}


def test_fs_an_older_shallow_checkout_moves_to_the_release(host):
    slot_env(host)
    r = fs(host, rel=OLD)                        # an older router: no such route (404)
    assert r.rc == 3 and git(host.root / "image-src", "rev-parse", "HEAD") == host.old
    host.listed(host.doc("github", "local"))
    for _ in range(2):                           # and once more, the tag already here
        r = built(host, fs(host))
        assert r.lan and "the same commit" in r.out
        assert [x for x in r.cmds("git") if x != ENDS] == [x.replace(GITHUB, "<work>/release.git") for x in fs_lines(False)]
        assert git(host.root / "image-src", "rev-list", "--count", "HEAD") == "1"


@pytest.mark.parametrize("answer", [
    (500, b"{}"), (401, b"{}"), (302, b""), (200, b"<html>"), (200, b"[]"), (200, b"{}"),
    (200, b'{"sources": 5}'), (200, b"[" * 50000), None])
def test_fs_a_list_that_cannot_be_read_is_one_note_and_github(host, answer):
    slot_env(host, url="" if answer else "https://127.0.0.1:9")
    if answer:
        host.listed(answer[1], answer[0])
    r = built(host, fs(host))
    assert r.cmds() == fs_lines() and r.lan == []
    assert r.text.count("release source list could not be read") == 1


def test_fs_another_router_certificate_is_a_loud_note_and_github(host):
    """As before the list: the update itself needs no router (v0.181.363 review, M1)."""
    slot_env(host, fp="AB:" * 31 + "AB")
    host.listed(host.doc("github", "local"))
    was = (host.root / "slot.env").read_bytes()
    r = built(host, fs(host))
    assert "is not FOUNDRY_TLS_FINGERPRINT" in r.err and "only GitHub is used" in r.err
    assert r.tls == [] and r.lan == [] and r.cmds("git") == fs_lines()   # so no key was sent
    assert r.block() == [("studio", REL, "no")]
    assert was


@pytest.mark.parametrize("content", [None, b"", b"bad key\r\nX-Evil: 1", b"\xff\xfe"])
def test_fs_without_a_usable_key_the_list_is_read_without_one(host, content):
    slot_env(host, key=False)
    if content is not None:
        (host.root / "slot-key").mkdir()
        (host.root / "slot-key" / "slot-key.txt").write_bytes(content)
    row = {k: v for k, v in host.row("local").items() if not k.startswith("read_")}
    host.listed(host.doc({**row, "read_account": "key_needed"}, "github"))
    r = built(host, fs(host))
    assert [h.get("Authorization") for _p, h in r.tls] == [None]
    assert "cannot read the slot's key" in r.text and "did not give" in r.out
    assert "X-Evil" not in r.text and "<work>/release.git" in r.cmds("git")[1]


def test_fs_a_fork_wins_and_a_source_folder_needs_no_list(host):
    fork = posix(host.gh.root / f"{GH_REPO}.git")
    host.listed(host.doc("github", "local"))
    slot_env(host, FOUNDRY_REPO=fork)
    r = fs(host)
    assert r.rc == 3 and r.block() == [] and r.tls == [] and r.lan == [], r.text
    wipe(host.root / "image-src")
    slot_env(host)
    r = fs(host, FOUNDRY_REPO=fork)
    assert r.rc == 3 and r.block() == [] and r.tls == [] and r.lan == [], r.text
    git(host.work, "checkout", "-q", f"v{REL}")
    r = fs(host, "--source", posix(host.work))   # as setup-host.sh calls it at its end
    assert r.rc == 3 and r.block() == [] and r.tls == [] and r.cmds() == []


@pytest.mark.parametrize("case", sorted(STOPS))
def test_fs_a_stop_changes_nothing(host, case):
    slot_env(host)
    assert fs(host, rel=OLD).rc == 3
    host.listed(host.doc("github", "local"))
    was = snapshot(host.root / "image-src"), (host.root / "slot.env").read_bytes()
    make_stop(host, case)
    r = fs(host)
    assert r.rc == 1 and STOPS[case] in r.err
    assert r.err.rstrip().endswith("stopped, nothing changed")
    assert (snapshot(host.root / "image-src"), (host.root / "slot.env").read_bytes()) == was
    assert r.cmds("git") == [] and "docker [build]" not in r.log


# ----------------------------------------------------------------------------- the text

def test_the_first_copy_of_an_installer_still_comes_from_github():
    say = "# This installer's own newer copy and its SHA256SUMS always come from GitHub"
    for path in (WS, SH):
        t = text_of(path)
        assert t.count(say) == 1
        assert t.index(say) < t.index("raw.githubusercontent.com/Vipast82/foundry-router/v$RV/") \
            < t.index("<<'RELEASE_FETCH'")
