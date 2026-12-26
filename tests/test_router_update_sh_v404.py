"""v0.181.404, install/router-update.sh: the helper that updates the router from its own page.

The shipped script runs with real git and real signatures (a throwaway key), on a checkout, data and
settings of its own. `docker`, `curl` and systemd are stand-ins (tests/fake_docker.py)."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.stand_in import stand_in
from tests.test_installer_sig_sh_r2a_v358 import (BASH, BLOCK_END, BLOCK_START, Keys, _pinned, _posix,  # noqa: F401
                                                  keys, needs_bash)
from tests.test_router_sh_sig_v372 import _cut, _git

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "router-update.sh"
OLD, NEW, NEXT = "0.181.9400", "0.181.9401", "0.181.9402"
LINUX = os.name != "nt"
pytestmark = [needs_bash, pytest.mark.skipif(not LINUX, reason="a script for the router's Linux machine")]

CURL = r'''#!/usr/bin/bash
out=""; url=""
while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2 ;; -m|--max-filesize) shift 2 ;; -*) shift ;; *) url="$1"; shift ;; esac; done
f="$STUB_DIR/rel/$(basename "$(dirname "$url")")-$(basename "$url")"
[ -f "$f" ] || exit 22
if [ -n "$out" ]; then cat "$f" > "$out"; else cat "$f"; fi
'''
SETPRIV = '''#!/usr/bin/bash
echo "setpriv $1 $2 $3 -> $*" >> "$STUB_DIR/log"
while case "$1" in --*) true ;; *) false ;; esac; do shift; done
exec "$@"
'''


def compose(port=11435, more=""):
    return f"services:\n  foundry-router:\n    port: {port}\n{more}"


class Machine:
    def __init__(self, tmp: Path, kp: Keys):
        self.tmp, self.keys = tmp, kp
        self.src, self.bare, self.app = tmp / "src", tmp / "remote.git", tmp / "srv" / "router"
        self.stub, self.root = tmp / "stub", tmp / "root"
        (self.stub / "rel").mkdir(parents=True)
        (self.root / "etc/systemd/system").mkdir(parents=True)
        (self.root / "run/systemd/system").mkdir(parents=True)
        self.app.parent.mkdir()
        self.src.mkdir()
        self.commits = {}
        _git(self.src, "init", "-q")
        (self.src / "docker-compose.yml").write_text(compose())
        (self.src / "docs.md").write_text("one\ntwo\nthree\n")
        (self.src / ".gitignore").write_text("data/\nconfig/\n.env\n")
        self.release(OLD)
        _git(tmp, "clone", "-q", "--bare", str(self.src), str(self.bare))
        _git(tmp, "clone", "-q", str(self.bare), str(self.app))
        for d in ("data", "config"):
            (self.app / d).mkdir()
        con = sqlite3.connect(self.app / "data" / "foundry.sqlite")
        con.executescript("CREATE TABLE a (id INTEGER PRIMARY KEY, t TEXT); INSERT INTO a (t) VALUES ('mine');"
                          "CREATE TABLE ug_state (key TEXT PRIMARY KEY, value TEXT);"
                          "INSERT INTO ug_state VALUES ('stop:claude', '{\"state\": \"stopped\"}');")
        con.close()
        (self.app / "config" / "config.yaml").write_text("config_version: 5\nnote: mine\n")
        self.docker = {
            "images": {"sha256:" + OLD: {"version": OLD, "behave": ""}},
            "tags": {"foundry-router:latest": "sha256:" + OLD},
            "container": {
                "running": True, "restarts": 0, "image": "sha256:" + OLD, "ref": "foundry-router:latest",
                "data": str(self.app / "data"), "config": str(self.app / "config"), "port": "11435",
                "env": ["PATH=/x", "KEY="], "labels": {
                    "project": "router", "service": "foundry-router", "project.working_dir": str(self.app),
                    "project.config_files": str(self.app / "docker-compose.yml")}}}
        self.save()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        stand_in(self.bin / "docker", f'#!/bin/sh\nexec "{sys.executable}" "{ROOT}/tests/fake_docker.py" "$@"\n')
        stand_in(self.bin / "curl", CURL)
        stand_in(self.bin / "setpriv", SETPRIV.replace("$STUB_DIR", str(self.stub)))
        stand_in(self.bin / "id", '#!/bin/sh\n[ "$1" = -u ] && echo 0 || exec /usr/bin/id "$@"\n')
        stand_in(self.bin / "chown", '#!/bin/sh\nexit 0\n')
        stand_in(self.bin / "sleep", '#!/bin/sh\nexit 0\n')
        stand_in(self.bin / "systemctl", '#!/bin/sh\necho "systemctl $*" >> "$STUB_DIR/log"\n')
        text = SCRIPT.read_text(encoding="utf-8")
        for a, b in ((r'^ROOT=""', f'ROOT="{self.root}"'), (r"^REPO=\S+", f"REPO=file://{self.bare}"),
                     (r"^SPARE_KB=\d+", "SPARE_KB=1"), (r"^WAIT_TRIES=\d+", "WAIT_TRIES=31")):
            text, n = re.subn(a, b, text, flags=re.M)
            assert n == 1, a
        block = _cut(text, BLOCK_START, BLOCK_END)
        text = text.replace(block, re.sub(r"^RELEASE_SIGNERS='.*'$", f"RELEASE_SIGNERS='{kp.release}'", block, flags=re.M))
        self.script = tmp / "router-update.sh"
        self.script.write_text(text, encoding="utf-8")

    def save(self):
        (self.stub / "docker.json").write_text(json.dumps(self.docker))

    @property
    def d(self):
        return json.loads((self.stub / "docker.json").read_text())

    def release(self, v, behave="", files=None, sign="release", commit=None):
        (self.src / "foundry_router").mkdir(exist_ok=True)
        (self.src / "install").mkdir(exist_ok=True)
        (self.src / "foundry_router" / "__init__.py").write_text(f'__version__ = "{v}"\n')
        stand_in(self.src / "install" / "router-update.sh", f"#!/bin/bash\n# of {v}\n")
        (self.src / "BEHAVE").write_text(behave)
        for n, t in (files or {}).items():
            (self.src / n).write_text(t)
        _git(self.src, "add", "-A")
        _git(self.src, "commit", "-q", "-m", v)
        _git(self.src, "tag", "-a", f"v{v}", "-m", v)
        self.commits[v] = _git(self.src, "rev-parse", "HEAD")
        if self.bare.exists():
            _git(self.src, "push", "-q", str(self.bare), "HEAD:refs/heads/main", f"v{v}")
        self.sums(v, sign, commit)

    def sums(self, v, sign="release", commit=None, says=None):
        text = f"{'0' * 64}  install/router.sh\n@release  {says or v}\n@file  SHA256SUMS\n@commit  {commit or self.commits[v]}\n".encode()
        (self.stub / "rel" / f"v{v}-SHA256SUMS").write_bytes(text)
        if sign:
            (self.stub / "rel" / f"v{v}-SHA256SUMS.sig").write_bytes(self.keys.sign(text, sign))

    def run(self, *args, **env):
        e = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "STUB_DIR": str(self.stub),
             "STUB_ROOT": str(ROOT), "HOME": str(self.tmp), "PYTHONDONTWRITEBYTECODE": "1",
             **{k: str(v) for k, v in env.items()}}
        # the script empties the environment for git and compose: the stand-ins find theirs here
        stand_in(self.bin / "docker", "#!/bin/sh\n" + "".join(
            f'export {k}="{e[k]}"\n' for k in e if k.startswith("STUB_")) +
            f'exec "{sys.executable}" "{ROOT}/tests/fake_docker.py" "$@"\n')
        cmd = [BASH, str(self.script), *args]
        if "STUB_PIPE" in env:
            cmd = [BASH, "-c", '"$@" | cat; exit "${PIPESTATUS[0]}"', "x", *cmd]
        r = subprocess.run(cmd, env=e, capture_output=True, text=True, timeout=300,
                           start_new_session=True, stdin=subprocess.DEVNULL)
        self.out = r.stdout + r.stderr
        return r.returncode

    def serve_a_while(self, turns=30):
        """The service, until it has looked for a request so many times."""
        n = self.stub / "n"
        stand_in(self.bin / "sleep", f'#!/bin/sh\nn=$(cat {n} 2>/dev/null || echo 0); echo $((n+1)) > {n}\n'
                                     f'[ "$n" -lt {turns} ] || kill -9 $PPID\n')
        n.unlink(missing_ok=True)
        assert self.run("serve", ONCE=1) == -9, self.out
        stand_in(self.bin / "sleep", "#!/bin/sh\nexit 0\n")

    def now(self, v=NEW, *more, **env):
        return self.run("now", v, "--yes", *more, **env)

    @property
    def st(self):
        return self.root / "var/lib/foundry-router-update"

    @property
    def result(self):
        return json.loads((self.st / "result").read_text())

    def page(self):
        return json.loads((self.app / "data" / "update" / "status.json").read_text())

    def head(self):
        return _git(self.app, "rev-parse", "HEAD")

    def rows(self, sql="SELECT t FROM a"):
        con = sqlite3.connect(self.app / "data" / "foundry.sqlite")
        try:
            return [r[0] for r in con.execute(sql)]
        except sqlite3.OperationalError:
            return []
        finally:
            con.close()

    def log(self):
        return (self.stub / "log").read_text()

    def as_before(self, touched=False):
        c = self.d["container"]
        assert c["running"] and c["image"] == "sha256:" + OLD, self.out
        assert self.d["tags"]["foundry-router:latest"] == "sha256:" + OLD
        assert self.head() == self.commits[OLD]
        assert self.rows() == ["mine"] and self.rows("SELECT v FROM seen") == ([NEW] if touched else [])
        assert not (self.st / "state").exists()


@pytest.fixture
def m(tmp_path, keys):  # noqa: F811
    x = Machine(tmp_path, keys)
    x.release(NEW, "marks", {"docs.md": "one\ntwo\nthree\nfour\n"})
    return x


def test_an_update_builds_the_signed_commit_and_moves_the_checkout(m):
    assert m.now() == 0, m.out
    d, r = m.d, m.result
    assert d["container"]["running"] and d["container"]["image"] == "sha256:" + NEW
    assert d["tags"]["foundry-router:previous"] == "sha256:" + OLD
    assert m.head() == m.commits[NEW] and _git(m.app, "symbolic-ref", "--short", "HEAD") == "main"
    assert r["state"] == "done" and (r["version"], r["from"]) == (NEW, OLD)
    assert {f["name"] for f in r["copy"]["files"]} == {"foundry.sqlite"}
    assert m.rows() == ["mine"] and m.rows("SELECT v FROM seen") == [NEW]
    assert m.page()["last"] == r
    keep = sqlite3.connect(m.st / "keep/data/foundry.sqlite")
    assert keep.execute("SELECT t FROM a").fetchall() == [("mine",)]
    assert oct((m.st).stat().st_mode & 0o777) == "0o700"
    assert "nothing newer" in (m.run("now", "--yes") == 0 and m.out)


def test_the_newest_release_is_taken_and_older_built_images_go(m):
    assert m.now() == 0, m.out
    m.release("0.181.9500")
    m.release(NEXT)
    assert m.run("now", "--yes") == 0, m.out
    assert m.d["container"]["image"] == "sha256:0.181.9500"
    m.release("0.181.9501")
    assert m.run("now", "--yes") == 0, m.out
    assert sorted(m.d["tags"]) == ["foundry-router:latest", "foundry-router:previous",
                                   "foundry-router:u-0.181.9500", "foundry-router:u-0.181.9501"]


def test_only_the_steps_near_the_end_stop_the_router(m):
    m.now()
    log = m.log()
    stop = log.index(" stop -t 60")
    assert log.index("build -t") < log.index("update_copy check") < log.index("update_copy plan") < stop
    assert stop < log.index("update_copy save") < log.index("up --no-start") < log.index("\nstart foundry-router")
    assert all("--network none" in x and "--cap-drop ALL" in x and "--read-only" in x
               for x in log.splitlines() if "update_copy" in x)


# ------------------------------------------------------------------ nothing happens

def broken_off(m, at, v=NEW, **env):
    assert m.now(v, STUB_KILL=at, **env) == -9, m.out
    assert (m.st / "state").exists()


def by_hand(m, v):
    """A person updates the router the way they did before."""
    _git(m.app, "fetch", "-q", "--tags")
    _git(m.app, "merge", "-q", "--ff-only", m.commits[v])
    m.docker = m.d
    m.docker["images"]["sha256:" + v] = {"version": v, "behave": ""}
    m.docker["tags"]["foundry-router:latest"] = "sha256:" + v
    m.docker["container"].update(image="sha256:" + v, running=True)
    m.save()
    con = sqlite3.connect(m.app / "data" / "foundry.sqlite")
    con.execute("INSERT INTO a (t) VALUES ('later')")
    con.commit()
    con.close()


def refused(m, words, v=NEW, *more, **env):
    assert m.now(v, *more, **env) == 1, m.out
    assert words in m.out, m.out
    assert "stop -t" not in m.log() and "up " not in m.log()
    m.as_before()
    assert m.result["state"] == "failed" and words in m.result["reason"]


def test_an_unsigned_or_wrongly_signed_release_is_refused(m):
    m.sums(NEW, "other")
    refused(m, "is not signed by the release key")
    assert "build -t" not in m.log()
    m.sums(NEW, says=NEXT)
    refused(m, "is signed for another release")
    m.sums(NEW)
    (m.stub / "rel" / f"v{NEW}-SHA256SUMS.sig").unlink()
    refused(m, "is not signed", FOUNDRY_ALLOW_UNVERIFIED="1")


def test_a_tag_on_another_commit_than_the_signed_one_is_refused(m):
    m.sums(NEW, commit=m.commits[OLD])
    refused(m, "which its signed list names")
    assert "build -t" not in m.log()


def test_an_older_release_or_the_same_is_refused(m):
    assert m.now("0.181.9399") == 0 and "nothing newer" in m.out
    assert m.now(OLD) == 0 and "nothing newer" in m.out
    m.as_before()


@pytest.mark.parametrize("lie", ["0.0.1", "99.0.0"])
def test_what_a_program_in_the_router_says_about_its_version_does_not_count(m, lie):
    _git(m.app, "checkout", "-q", f"v{OLD}")
    m.docker["lie"] = lie
    m.save()
    assert m.now(OLD) == 0 and "nothing newer" in m.out
    assert "build -t" not in m.log()
    m.docker["lie"] = ""
    m.save()
    assert m.now() == 0 and m.result["from"] == OLD, m.out


def test_a_checkout_that_is_already_further_is_not_taken_back(m):
    m.release(NEXT)
    _git(m.app, "fetch", "-q", "--tags")
    _git(m.app, "checkout", "-q", f"v{NEXT}")
    assert m.now() == 1 and "is not newer than the checkout" in m.out, m.out
    assert m.head() == m.commits[NEXT] and "build -t" not in m.log()
    assert m.now(NEXT) == 0 and m.d["container"]["image"] == "sha256:" + NEXT, m.out      # but built, yes


def test_a_release_without_its_signed_list_yet(m):
    (m.stub / "rel" / f"v{NEW}-SHA256SUMS").unlink()
    refused(m, "could not be read")


def test_a_build_that_fails_leaves_the_router_running(m):
    m.release(NEXT, "nobuild")
    refused(m, "could not be built", NEXT)
    assert "pip could not find a package" in m.result["log"]


def test_an_image_that_does_not_load_is_not_used(m):
    m.release(NEXT, "noload")
    refused(m, "does not load", NEXT)
    assert "No module named 'gone'" in m.result["reason"]
    assert f"foundry-router:u-{NEXT}" not in m.d["tags"]


def test_no_room_for_the_copy(m):
    refused(m, "no room for the copy", STUB_SPARE=1 << 60)
    assert "Data -> Storage" in m.out


def test_without_a_copy_only_when_asked_for_here(m):
    assert m.now(NEW, "--no-copy", STUB_SPARE=1 << 60) == 0, m.out
    assert m.result["copy"] is None and "update_copy save" not in m.log()
    kept = json.loads((m.app / "data/update/limits.json").read_text())       # but the stops go along
    assert [r[0] for r in kept["rows"]] == ["stop:claude"]


def test_a_checkout_with_commits_of_its_own(m):
    (m.app / "mine.txt").write_text("x")
    _git(m.app, "add", "-A")
    _git(m.app, "commit", "-q", "-m", "mine")
    head = m.head()
    assert m.now() == 1 and "commits of its own" in m.out, m.out
    assert m.head() == head and m.d["container"]["image"] == "sha256:" + OLD


def test_changes_that_the_release_does_not_touch_stay(m):
    (m.app / "docker-compose.yml").write_text(compose(more="    # on my own address\n"))
    (m.app / "notes.txt").write_text("not in git")
    assert m.now() == 0, m.out
    assert "my own address" in (m.app / "docker-compose.yml").read_text() and m.head() == m.commits[NEW]
    assert (m.app / "notes.txt").exists()


def test_a_file_changed_here_and_in_the_release(m):
    (m.app / "docs.md").write_text("mine\n")
    refused(m, "docker-compose.override.yml")
    assert "docs.md" in m.result["reason"] and (m.app / "docs.md").read_text() == "mine\n"


def test_a_change_in_the_routers_own_code_is_never_lost(m):
    (m.app / "foundry_router" / "__init__.py").write_text(f'__version__ = "{OLD}"  # mine\n')
    refused(m, "is part of the router itself")


def test_a_checkout_that_the_router_can_write_is_refused(m):
    m.docker["container"]["more"] = [str(m.app.parent)]
    m.save()
    assert m.now() == 1 and "the router itself can write" in m.out, m.out
    assert "build" not in m.log()
    m.docker["container"]["more"] = []
    m.save()
    (m.app / "docker-compose.yml").chmod(0o666)
    assert m.now() == 1 and "chmod o-w" in m.out, m.out


def test_a_folder_above_that_everybody_can_write_is_refused(m):
    m.app.parent.chmod(0o777)
    assert m.now() == 1 and "a folder above" in m.out, m.out
    m.app.parent.chmod(0o1777)
    assert m.now() == 0, m.out


@pytest.mark.parametrize("text", ["include:\n  - ./config/x.yml\n", "services: {a: {extends: {file: config/x.yml}}}\n",
                                  'services:\n  a:\n    "extends": b\n'])
def test_compose_files_that_name_others_are_refused(m, text):
    (m.app / "docker-compose.override.yml").write_text(text)
    assert m.now() == 1 and "uses include or extends" in m.out, m.out
    assert "build -t" not in m.log()


def test_an_override_put_beside_the_file_later_counts(m):
    (m.app / "install").mkdir(exist_ok=True)
    m.release(NEXT, "", {"install/other.yml": "environment: [TZ=UTC]\n"})         # (another machine's file)
    assert m.now(NEXT) == 0, m.out
    m.docker = m.d
    m.release("0.181.9403", "")
    m.docker["container"]["env"] = ["PATH=/x", "KEY=", "TZ=Mars"]
    m.save()
    assert m.now("0.181.9403") == 1 and "without TZ which" in m.out, m.out
    assert m.d["container"]["image"] == "sha256:" + NEXT and m.d["container"]["running"]
    (m.app / "docker-compose.override.yml").write_text("# include: nothing\nservices: {foundry-router: {environment: [TZ=Mars]}}\n")
    m.docker = m.d
    m.docker["container"]["env"].append("TZ=Mars")
    m.save()
    assert m.now("0.181.9403") == 0 and "TZ=Mars" in m.d["container"]["env"], m.out


def test_a_variable_that_the_release_itself_drops_is_no_loss(m):
    m.release(NEXT, "", {"docker-compose.yml": compose(more="    # environment: OLD_ONE=1\n")})
    assert m.now(NEXT) == 0, m.out
    m.docker = m.d
    m.docker["container"]["env"].append("OLD_ONE=1")
    env = m.tmp / "foundry.env"                      # (and with a file that lies elsewhere)
    env.write_text("")
    m.docker["container"]["labels"]["project.environment_file"] = str(env)
    m.save()
    m.release("0.181.9403", "", {"docker-compose.yml": compose()})
    assert m.now("0.181.9403") == 0 and "OLD_ONE=1" not in m.d["container"]["env"], m.out


def test_the_networks_stay(m):
    m.docker["container"]["networks"] = ["mine"]
    m.save()
    m.release(NEXT, "", {"docker-compose.yml": compose(more="    network: other\n")})
    assert m.now(NEXT) == 1 and "would lack ports, folders, networks or hosts of the old one (network mine)" in m.out, m.out
    m.as_before()


def test_the_copy_is_made_as_the_user_the_router_runs_as(m):
    m.docker["container"]["user"] = "1234:1234"
    m.save()
    assert m.now() == 0, m.out
    runs = [x for x in m.log().splitlines() if "target=/keep" in x]
    assert len(runs) == 2 and all("--user 1234:1234" in x for x in runs)


def test_a_container_that_compose_did_not_start(m):
    m.docker["container"]["labels"] = {}
    m.save()
    assert m.now() == 1 and "not started with docker compose" in m.out


# ------------------------------------------------------------------ the kinds of checkout

def test_a_checkout_on_a_tag_goes_to_the_next_tag(m):
    _git(m.app, "checkout", "-q", f"v{OLD}")
    assert m.now() == 0, m.out
    assert m.head() == m.commits[NEW] and subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=m.app).returncode == 1


@pytest.mark.parametrize("how", ["branch", "tag"])
def test_a_shallow_checkout(m, how):
    m.release(NEXT, "marks")
    keep = m.tmp / "keep-dirs"
    keep.mkdir()
    for d in ("data", "config"):
        shutil.move(m.app / d, keep / d)
    shutil.rmtree(m.app)
    a = ["--branch", f"v{OLD}"] if how == "tag" else ["--branch", "old"]
    _git(m.src, "push", "-q", str(m.bare), f"{m.commits[OLD]}:refs/heads/old")
    _git(m.tmp, "clone", "-q", "--depth", "1", *a, f"file://{m.bare}", str(m.app))
    for d in ("data", "config"):
        shutil.move(keep / d, m.app / d)
    assert m.now(NEXT) == 0, m.out
    assert m.head() == m.commits[NEXT] and m.d["container"]["image"] == "sha256:" + NEXT


def test_git_runs_as_the_owner_of_the_checkout_and_without_its_hooks(m):
    stand_in(m.app / ".git" / "hooks" / "post-merge", f"#!/bin/sh\ntouch {m.tmp}/hook-ran\n")
    stand_in(m.app / ".git" / "hooks" / "post-checkout", f"#!/bin/sh\ntouch {m.tmp}/hook-ran\n")
    _git(m.app, "config", "core.fsmonitor", f"touch {m.tmp}/hook-ran;")
    assert m.now() == 0, m.out
    assert not (m.tmp / "hook-ran").exists()
    if os.getuid():
        uid = f"--reuid={os.getuid()}"
        assert all(uid in x for x in m.log().splitlines() if x.startswith("setpriv ")) and uid in m.log()


# ------------------------------------------------------------------ going back

@pytest.mark.parametrize("how", ["dead", "crash", "wontstart"])
def test_a_version_that_does_not_come_back_is_replaced_by_the_one_before(m, how):
    m.release(NEXT, how)
    assert m.now(NEXT) == 1, m.out
    m.as_before()
    assert (m.app / "config" / "config.yaml").read_text() == "config_version: 5\nnote: mine\n"
    r = m.result
    assert r["state"] == "back" and f"runs v{OLD} again, with its databases" in r["reason"]
    assert "last lines" in r["log"] and m.page()["last"]["state"] == "back"
    # and the next good release goes through
    m.release("0.181.9403")
    assert m.now("0.181.9403") == 0, m.out


def test_going_back_without_a_copy_says_so(m):
    m.release(NEXT, "dead")
    assert m.now(NEXT, "--no-copy") == 1
    assert "No copy was made" in m.result["reason"] and m.rows("SELECT v FROM seen") == [NEXT]
    assert m.d["container"]["image"] == "sha256:" + OLD and m.d["container"]["running"]


@pytest.mark.parametrize("compose_text,words", [(compose() + "BROKEN", "does not accept"),
                                                (compose(9), "of the old one (port 0.0.0.0 11435")])
def test_a_compose_file_that_does_not_fit(m, compose_text, words):
    m.release(NEXT, "", {"docker-compose.yml": compose_text})
    assert m.now(NEXT) == 1 and words in m.out, m.out
    m.as_before()


def test_a_setting_from_the_shell_that_started_it_is_not_lost(m):
    m.docker["container"]["env"] = ["PATH=/x", "KEY=sk-private"]
    m.save()
    assert m.now() == 1 and "without KEY which" in m.out and "sk-private" not in m.out, m.out
    m.as_before()
    (m.app / ".env").write_text("KEY=sk-private\n")
    assert m.now() == 0, m.out


@pytest.mark.parametrize("fail,words", [("stop -t 60 foundry-router", "could not be stopped"),
                                        ("update_copy save", "could not be copied"),
                                        ("up --no-start", "could not make the container")])
def test_a_step_that_fails_brings_the_old_one_back(m, fail, words):
    assert m.now(STUB_FAIL=fail) == 1 and words in m.out, m.out
    m.as_before()


def test_when_going_back_fails_nothing_runs_until_a_person_looked(m):
    m.release(NEXT, "dead")
    assert m.now(NEXT, STUB_FAIL="update_copy restore") == 1
    assert "A person has to look" in m.out and m.result["state"] == "stuck"
    assert (m.st / "keep" / "manifest.json").exists()
    before = m.d
    assert m.now() == 1 and "A person has to look" in m.out and m.d == before
    # he puts it right by hand
    m.docker = m.d
    m.docker["tags"]["foundry-router:latest"] = "sha256:" + OLD
    _git(m.app, "reset", "-q", "--keep", m.commits[OLD])
    m.docker["container"].update(image="sha256:" + OLD, running=True)
    m.save()
    assert m.run("clear") == 0, m.out
    assert m.now() == 0, m.out


def test_a_router_without_its_port_does_not_count_as_running(m):
    """Something else took the port while the router was stopped. After a start that failed on it, Docker
    starts the container without port and network: healthy inside, and out of reach for everybody."""
    m.release(NEXT, "dead")
    m.docker["port_taken"] = True
    m.save()
    assert m.now(NEXT) == 1 and m.result["state"] == "stuck", m.out
    assert "address already in use" in m.out
    assert m.run("back") == 1 and m.result["state"] == "stuck", m.out
    assert "address already in use" in m.out and not m.d["container"]["running"]
    m.docker = m.d
    m.docker["port_taken"] = False
    m.save()
    assert m.run("back") == 0, m.out
    m.as_before()
    assert not m.d["container"].get("portless") and m.result["state"] == "back"


@pytest.mark.parametrize("mode", ["host", "container:0123abcd"])
def test_a_router_in_another_network_has_no_port_of_its_own(m, mode):
    m.docker["container"]["mode"] = mode
    m.save()
    assert m.now() == 0, m.out


# ------------------------------------------------------------------ the machine goes away

POINTS = ["build -t", "update_copy check", "config -q", " stop -t 60", "update_copy save", "tag foundry-router:u-",
          "up --no-start", "start foundry-router", "exec foundry-router python -c"]


@pytest.mark.parametrize("at", POINTS)
def test_an_update_broken_off_at_any_step_is_undone_or_finished_at_the_next_start(m, at):
    if at.startswith("exec"):                    # it answers for the first time as the machine goes
        assert m.now(STUB_KILL=at, STUB_WHEN=NEW) == -9, m.out
    else:
        assert m.now(STUB_KILL=at) == -9, m.out
    assert (m.st / "state").exists()
    m.serve_a_while(120)
    c = m.d["container"]
    assert c["running"] and not (m.st / "state").exists() and not (m.st / "stuck").exists(), m.out
    v = c["image"][7:]
    assert m.head() == m.commits[v] and m.rows() == ["mine"] and m.d["tags"]["foundry-router:latest"] == c["image"]
    if v == OLD:
        assert m.result["state"] in ("failed", "back") and "broken off" in m.result["reason"]
        assert m.now() == 0, m.out
    else:
        assert at.startswith("exec") and m.result["state"] == "done"


def test_a_going_back_that_is_broken_off_is_done_again(m):
    m.release(NEXT, "dead")
    assert m.now(NEXT, STUB_KILL="update_copy restore") == -9
    assert m.now(NEW) == 0, m.out            # first it goes back, then it updates
    assert m.rows("SELECT v FROM seen") == [NEW]


def test_a_slow_answer_after_the_start_is_no_reason_to_go_back(m):
    assert m.now() == 0
    m.release(NEXT, "marks")
    (m.stub / "slow").write_text("4")
    assert m.now(NEXT) == 0, m.out


def test_nothing_is_put_back_over_a_router_that_was_updated_by_hand_since(m):
    m.release(NEXT, "marks")
    broken_off(m, "start foundry-router")
    by_hand(m, NEXT)
    m.serve_a_while(3)
    assert m.rows() == ["mine", "later"] and m.d["container"]["image"] == "sha256:" + NEXT and m.head() == m.commits[NEXT]
    assert not (m.st / "state").exists() and "changed by hand since" in m.result["reason"]
    aside = list(m.st.glob("keep-*"))
    assert len(aside) == 1 and str(aside[0]) in m.result["reason"] and (aside[0] / "manifest.json").exists()


@pytest.mark.parametrize("sig", ["INT", "HUP", "TERM"])
@pytest.mark.parametrize("at", ["build -t", " stop -t 60", "update_copy save", "start foundry-router"])
def test_stopped_by_hand_is_undone(m, at, sig):
    """Ctrl-C and a lost connection reach every process in front; the way back ignores them."""
    assert m.now(STUB_SIG=f"{sig}:{at}") == 1, m.out
    m.as_before(touched=False)
    assert "broken off" in m.result["reason"] or "could not" in m.result["reason"] or "does not start" in m.result["reason"]


@pytest.mark.parametrize("again", ["update_copy restore", "logs --tail", "stop -t 60 foundry-router", "up -d",
                                   "tag sha256:"])
def test_a_second_ctrl_c_does_not_break_the_way_back(m, again):
    m.release(NEXT, "dead")
    # (the first at the start of the new version, the second somewhere in the way back)
    assert m.now(NEXT, STUB_SIG=f"INT:start foundry-router|INT:{again}") == 1, m.out
    m.as_before()
    assert (m.stub / "interrupted0").exists() and (m.stub / "interrupted1").exists() and not (m.st / "stuck").exists()


def test_a_reader_that_goes_away_does_not_stop_the_way_back(m):
    m.release(NEXT, "dead")
    assert m.now(NEXT, STUB_PIPE="logs --tail") == 1
    m.as_before()
    assert m.result["state"] == "back"


def test_a_long_break_before_the_start_needs_nobody(m):
    broken_off(m, "rm -f foundry-router-update-work", STUB_WHEN=NEW)
    s = m.st / "state"
    s.write_text(re.sub(r"^T=.*$", "T=1000", s.read_text(), flags=re.M))
    m.serve_a_while(120)
    m.as_before()
    assert not (m.st / "stuck").exists()


def test_an_old_copy_is_put_back_only_when_a_person_says_so(m):
    broken_off(m, "start foundry-router")
    s = m.st / "state"
    s.write_text(re.sub(r"^T=.*$", "T=1000", s.read_text(), flags=re.M))
    m.serve_a_while(120)
    assert (m.st / "stuck").exists() and "update_copy restore" not in m.log() and "hours ago" in (m.st / "stuck").read_text()
    assert m.run("back") == 0, m.out
    m.as_before()
    assert m.result["state"] == "back" and not (m.st / "stuck").exists()


def test_one_that_runs_after_the_break_is_finished_however_old(m):
    assert m.now(STUB_KILL="exec foundry-router python -c", STUB_WHEN=NEW) == -9
    s = m.st / "state"
    s.write_text(re.sub(r"^T=.*$", "T=1000", s.read_text(), flags=re.M))
    m.serve_a_while(3)
    assert m.result["state"] == "done" and not s.exists()


def test_a_container_that_never_started_needs_no_copy_put_back(m):
    broken_off(m, "rm -f foundry-router-update-work", STUB_WHEN=NEW)
    assert "STEP=switch" in (m.st / "state").read_text()
    m.serve_a_while(120)
    assert "update_copy restore" not in m.log()
    m.as_before()


def test_one_that_docker_started_by_itself_gets_its_databases_back(m):
    broken_off(m, "rm -f foundry-router-update-work", STUB_WHEN=NEW)
    m.docker = m.d
    m.docker["container"]["started"] = True
    m.save()
    con = sqlite3.connect(m.app / "data" / "foundry.sqlite")
    con.execute("INSERT INTO a (t) VALUES ('of the new one')")
    con.commit()
    con.close()
    m.serve_a_while(120)
    m.as_before()


def test_what_the_old_version_wrote_after_going_back_is_not_lost(m):
    m.release(NEXT, "dead")
    assert m.now(NEXT, STUB_KILL="exec foundry-router python -c", STUB_WHEN=OLD) == -9
    s = m.st / "state"
    assert "STEP=again" in s.read_text()
    con = sqlite3.connect(m.app / "data" / "foundry.sqlite")
    con.execute("INSERT INTO a (t) VALUES ('later')")
    con.commit()
    con.close()
    m.serve_a_while(3)
    assert m.rows() == ["mine", "later"] and not s.exists() and m.result["state"] == "back"


def test_the_service_takes_up_what_was_started_by_hand(m):
    n = m.stub / "n"
    broken_off(m, " stop -t 60")
    # the service was already waiting: it sees the note and not a restart
    m.run("setup")
    text = m.script.read_text()
    m.script.write_text(text.replace("        locked; unfinished; unlocked\n", "", 1))
    n.unlink(missing_ok=True)
    m.serve_a_while(120)
    m.as_before()


def test_options_of_a_broken_off_update_do_not_go_on(m):
    assert m.now(NEW, "--no-copy", STUB_KILL=" stop -t 60") == -9
    assert m.now() == 0, m.out
    assert m.result["copy"] and "update_copy save" in m.log()


def test_setup_waits_for_no_update(m):
    prep = m.st
    prep.mkdir(parents=True)
    import fcntl
    with open(prep / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert m.run("setup") == 1 and "another update is at work" in m.out
        assert m.run("now", NEW, "--yes") == 1 and "another update is at work" in m.out
    assert "systemctl" not in (m.log() if (m.stub / "log").exists() else "") and not (prep / "why").exists()


def test_after_a_failed_way_back_the_copy_is_never_lost(m):
    m.release(NEXT, "dead")
    assert m.now(NEXT, STUB_FAIL="update_copy restore") == 1 and (m.st / "stuck").exists()
    assert m.run("back", STUB_FAIL="update_copy restore") == 1 and (m.st / "stuck").exists()
    # `docker compose up -d` and a router that answers, but on the databases of the other version
    m.docker = m.d
    m.docker["images"]["sha256:" + NEXT]["behave"] = ""
    m.docker["container"]["running"] = True
    m.save()
    assert m.run("clear") == 0 and "Delete it when nothing is missing" in m.out, m.out
    aside = list(m.st.glob("keep-*"))
    assert len(aside) == 1 and (aside[0] / "manifest.json").exists()
    assert not (m.st / "state").exists()


def test_every_container_of_the_helper_can_be_found_and_ended(m):
    assert m.now() == 0
    log = m.log().splitlines()
    runs = [i for i, x in enumerate(log) if x.startswith("run ")]
    assert runs and all("--name foundry-router-update-work" in log[i] and "--init" in log[i] for i in runs)
    assert all(any(x.startswith("rm -f foundry-router-update-work") for x in log[i - 2:i]) for i in runs)
    assert any(x.startswith("rm -f") for x in log[max(runs):log.index("start foundry-router")])


def test_letters_cut_in_half_do_not_hide_the_result(m):
    m.release(NEXT, "nobuild")
    stand_in(m.bin / "tail", "#!/bin/sh\nprintf 'a\\303\\n'\n")          # (the first half of a letter)
    assert m.now(NEXT) == 1
    assert m.page()["last"]["state"] == "failed" and m.page()["last"]["log"] == "a\ufffd"


# ------------------------------------------------------------------ the service

def test_setup_installs_a_copy_of_its_own_and_a_service(m):
    assert m.run("setup") == 0, m.out
    lib = m.root / "usr/local/lib/foundry-router-update/router-update.sh"
    assert lib.read_text() == m.script.read_text()
    unit = (m.root / "etc/systemd/system/foundry-router-update.service").read_text()
    assert f"ExecStart=/bin/bash {lib} serve" in unit and "Restart=always" in unit
    assert "systemctl enable -q foundry-router-update.service" in m.log()
    assert m.run("status") == 0 and m.run("remove") == 0 and not lib.exists()
    assert m.page()["service"] is False


def test_without_systemd_the_command_is_shown(m):
    shutil.rmtree(m.root / "run")
    assert m.run("setup") == 0
    assert "no systemd" in m.out and "install/router-update.sh now" in m.out
    assert not (m.root / "usr").exists()


def test_a_router_before_404_is_told_so(m):
    m.docker["old"] = True
    m.save()
    assert m.run("setup") == 1 and "older than v0.181.404" in m.out


def ask(m, line):
    f = m.app / "data" / "update"
    f.mkdir(exist_ok=True)
    (f / "request").write_text(line)


def test_the_page_asks_and_the_service_does_it(m):
    assert m.run("setup") == 0
    nonce = "ab" * 16
    ask(m, f"update {NEW} {nonce}\n")
    assert m.run("serve", ONCE=1) == 0, m.out
    p = m.page()
    assert p["last"]["state"] == "done" and p["last"]["id"] == nonce and p["stuck"] is None
    assert p["facts"]["folder"] == str(m.app) and p["facts"]["branch"] == "main" and p["facts"]["blocked"] == ""
    assert not (m.app / "data/update/request").exists()
    lib = m.root / "usr/local/lib/foundry-router-update/router-update.sh"
    assert lib.read_text() == f"#!/bin/bash\n# of {NEW}\n"          # the helper of the new release


def test_the_service_makes_way_for_the_helper_of_an_update_by_hand(m):
    assert m.run("setup") == 0
    lib, flag = m.root / "usr/local/lib/foundry-router-update/router-update.sh", m.tmp / "new-one"
    n = m.stub / "n"
    stand_in(m.bin / "sleep", f"""#!/bin/sh
n=$(cat {n} 2>/dev/null || echo 0); echo $((n+1)) > {n}
[ "$n" != 3 ] || {{ printf '#!/bin/bash\necho "$1" > {flag}\n' > {lib}.new; mv -f {lib}.new {lib}; }}
[ "$n" -lt 40 ] || kill -9 $PPID
""")
    assert m.run("serve") == 0, m.out                # (the service's process goes on as the new one)
    assert flag.read_text() == "serve\n" and n.read_text() == "4\n"


@pytest.mark.parametrize("line", ["update 0.181.9401", "update 0.181.9401 " + "g" * 32, "rm -rf / " + "a" * 32,
                                  "update $(touch x) " + "a" * 32, "update 0.181.9401 " + "a" * 32 + "\nupdate 1.1.1 " + "b" * 32,
                                  pytest.param("x" * 100000, id="100000 letters")])
def test_any_other_line_does_nothing(m, line):
    m.run("setup")
    ask(m, line)
    m.serve_a_while()
    assert "build -t" not in m.log() and not (m.st / "result").exists()
    m.as_before()


def test_the_helper_never_opens_the_routers_folders_itself(m):
    """What lies in data/update could be a link: only the container's own user reads and writes there."""
    m.run("setup")
    outside = m.tmp / "outside"
    outside.write_text(f"update {NEW} {'a' * 32}")
    (m.app / "data/update").mkdir()
    (m.app / "data/update/request").symlink_to(outside)
    (m.app / "data/update/status.json").symlink_to(outside)
    m.serve_a_while()
    assert "build -t" not in m.log() and outside.read_text().startswith("update ")
    text = SCRIPT.read_text(encoding="utf-8")
    assert re.findall(r"^.*DATA_AT.*$", text, re.M) == [
        x for x in re.findall(r"^.*DATA_AT.*$", text, re.M) if "DATA_AT=$(insp" in x or 'find -P "$DATA_AT/update" -maxdepth 1 -name request -type f' in x]


def test_the_signature_block_is_the_installers_own():
    a = _cut((ROOT / "install/router.sh").read_text(encoding="utf-8"), BLOCK_START, BLOCK_END)
    b = _cut(SCRIPT.read_text(encoding="utf-8"), BLOCK_START, BLOCK_END)
    assert a == b and _pinned
    assert "unset FOUNDRY_ALLOW_UNVERIFIED FOUNDRY_REPO" in SCRIPT.read_text(encoding="utf-8")


def test_status_and_help(m):
    assert m.run("help") == 0 and "router-update.sh setup" in m.out
    assert m.run("status") == 0 and f"v{OLD}" in m.out
    m.docker["container"]["running"] = False
    m.save()
    assert m.run("status") == 0 and "it does not answer" in m.out
    assert m.run("whatever") == 2 and m.run("now", "--what") == 2 and m.run("now", "--container", "a b") == 2
