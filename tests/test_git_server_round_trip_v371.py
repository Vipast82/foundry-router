"""v0.181.371 (Roblox game factory plan, test strategy "Git hosting"): install/git-server.sh's own
`backup` and `restore`, run as a whole with real files: a real git repo, a real SQLite database and
a real zip on a NAS folder.

Only what needs a Linux server or root is a stand-in: root's id, runuser, chown, systemctl, the
Forgejo program (its `dump` writes the same layout Forgejo's does: app.ini, forgejo-db.sql, data/,
repos/) and curl's "is it up?". The script's folders are moved into the test's folder."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

from tests.stand_in import stand_in
from tests.test_create_lxc_sums_v356 import BASH, needs_bash
from tests.test_git_server_attach_r3_v359 import SCRIPT, _posix

FORGEJO = r'''
import os, sqlite3, sys, zipfile
work = sys.argv[sys.argv.index("--work-path") + 1]
conf = sys.argv[sys.argv.index("--config") + 1]
if "dump" not in sys.argv:
    sys.exit(0)
out = sys.argv[sys.argv.index("--file") + 1]
data = os.path.join(work, "data")
repos = os.path.join(data, "forgejo-repositories")
db = sqlite3.connect(os.path.join(data, "forgejo.db"))
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(conf, "app.ini")
    z.writestr("forgejo-db.sql", "\n".join(db.iterdump()) + "\n")
    for root, dirs, files in os.walk(data):
        inside = os.path.abspath(root).startswith(os.path.abspath(repos))
        base, top = (repos, "repos") if inside else (data, "data")
        for n in dirs + files:
            p = os.path.join(root, n)
            if n in ("forgejo.db", "forgejo-repositories"):
                continue
            z.write(p, top + "/" + os.path.relpath(p, base).replace(os.sep, "/"))
db.close()
'''
UNZIP = r'''
import sys, zipfile
a = [x for x in sys.argv[1:] if x != "-q"]
zipfile.ZipFile(a[0]).extractall(a[a.index("-d") + 1])
'''
SQLITE = r'''
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.executescript(sys.stdin.read())
db.close()
'''


class Server:
    def __init__(self, tmp: Path, up: bool = True):
        self.tmp, self.stub = tmp, tmp / "stub"
        self.work, self.nas = tmp / "forgejo", tmp / "nas"
        self.conf, self.state = tmp / "etc" / "app.ini", tmp / "state"
        for d in (self.stub, self.nas, self.conf.parent, self.state, self.work / "data"):
            d.mkdir(parents=True, exist_ok=True)
        py = _posix(sys.executable)

        def tool(name, body):
            # not "<name>.py": stub/sqlite3.py would be the sqlite3 module its own import finds
            stand_in(self.stub / f"{name}_tool.py", body)
            stand_in(self.stub / name, f'#!/usr/bin/bash\nexec "{py}" "{_posix(self.stub / name)}_tool.py" "$@"\n')
        tool("forgejo", FORGEJO)
        tool("unzip", UNZIP)
        tool("sqlite3", SQLITE)
        stand_in(self.stub / "python3", f'#!/usr/bin/bash\nexec "{py}" "$@"\n')
        stand_in(self.stub / "id", "#!/usr/bin/bash\necho 0\n")
        stand_in(self.stub / "hostname", "#!/usr/bin/bash\necho git-lan\n")
        stand_in(self.stub / "runuser", '#!/usr/bin/bash\nshift 3\nexec "$@"\n')
        self.up(up)
        for n in ("systemctl", "chown"):
            stand_in(self.stub / n, f'#!/usr/bin/bash\necho "{n} $*" >> "{_posix(tmp / "calls.log")}"\n')
        # nothing waits for real, and no package is installed
        stand_in(self.stub / "sleep", "#!/usr/bin/bash\n")
        stand_in(self.stub / "apt-get", "#!/usr/bin/bash\nexit 1\n")
        t = SCRIPT.read_text(encoding="utf-8")
        for k, v in (("STATE", self.state), ("WORK", self.work), ("CONF", self.conf),
                     ("BIN", self.stub / "forgejo"), ("RUNDIR", tmp / "run")):
            t, n = re.subn(rf"(?m)^{k}=\S+", lambda m, k=k, v=v: f'{k}="{_posix(v)}"', t, count=1)
            assert n == 1, k
        stand_in(tmp / "git-server.sh", t)
        stand_in(self.state / "git.env",
                 f"BACKUP_DIR={_posix(self.nas)}\nFJ_URL=https://127.0.0.1:3000\n")

    def up(self, on: bool):
        stand_in(self.stub / "curl", "#!/usr/bin/bash\n" + ("echo 200\n" if on else "exit 7\n"))

    def run(self, *args):
        env = {"PATH": _posix(self.stub) + ":/usr/bin", "LC_ALL": "C",
               "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
               "TMPDIR": _posix(self.tmp)}
        return subprocess.run([BASH, _posix(self.tmp / "git-server.sh"), *args], env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=180)

    # what a server holds
    def app_ini(self, key: str, addr: str):
        stand_in(self.conf, f"[server]\nROOT_URL = {addr}\n[security]\nSECRET_KEY = {key}\n"
                            f"INTERNAL_TOKEN = {key}-internal\n")

    def db(self, sql: str = ""):
        c = sqlite3.connect(self.work / "data" / "forgejo.db")
        try:
            if sql:
                c.executescript(sql)
                c.commit()
                return None
            return c.execute("SELECT name, note FROM repository ORDER BY id").fetchall()
        finally:
            c.close()


def _git(*a, cwd=None):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, env=env,
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _full(s: Server) -> tuple[Path, str]:
    """A server with one repo that has a commit, its database row, an avatar and its keys."""
    s.app_ini("old-key", "https://old.lan:3000/")
    s.db("CREATE TABLE repository (id INTEGER PRIMARY KEY, name TEXT, note TEXT);"
         "INSERT INTO repository VALUES (1, 'victor/game', 'it''s here');")
    (s.work / "data" / "avatars").mkdir()
    (s.work / "data" / "avatars" / "a.png").write_bytes(b"\x89PNG\x00\xff\r\n")
    src = s.tmp / "src"
    src.mkdir()
    _git("init", "-q", "-b", "main", cwd=src)
    (src / "a.lua").write_text("return 1\n", encoding="utf-8")
    _git("add", ".", cwd=src)
    _git("commit", "-q", "-m", "first", cwd=src)
    repo = s.work / "data" / "forgejo-repositories" / "victor" / "game.git"
    repo.parent.mkdir(parents=True)
    _git("clone", "-q", "--bare", str(src), str(repo))
    return repo, _git("rev-parse", "main", cwd=repo)


@needs_bash
def test_a_backup_brings_the_repos_the_database_and_the_keys_back(tmp_path):
    s = Server(tmp_path)
    repo, head = _full(s)
    r = s.run("backup")
    assert r.returncode == 0, r.stdout + r.stderr
    dumps = list(s.nas.glob("*"))
    assert [re.fullmatch(r"forgejo-dump-git-lan-\d{4}-\d\d-\d\d\.zip", d.name) is not None
            for d in dumps] == [True]                    # one file, no .part and no write test
    assert zipfile.ZipFile(dumps[0]).testzip() is None

    # a new, empty server with its own address and keys, and one repo made since
    shutil.rmtree(repo, onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
    (s.work / "data" / "avatars" / "a.png").unlink()
    s.db("DELETE FROM repository; INSERT INTO repository VALUES (9, 'victor/later', 'new');")
    s.app_ini("new-key", "https://new.lan:3000/")
    r = s.run("restore", "--from", _posix(dumps[0]), "--yes-replace-everything")
    assert r.returncode == 0, r.stdout + r.stderr
    assert s.db() == [("victor/game", "it's here")]
    assert _git("rev-parse", "main", cwd=repo) == head and not _git("fsck", "--strict", cwd=repo)
    assert _git("show", "main:a.lua", cwd=repo) == "return 1"
    assert (s.work / "data" / "avatars" / "a.png").read_bytes() == b"\x89PNG\x00\xff\r\n"
    ini = s.conf.read_text(encoding="utf-8")
    # the dump's keys, this server's own address
    assert "SECRET_KEY = old-key\n" in ini and "INTERNAL_TOKEN = old-key-internal" in ini
    assert "https://new.lan:3000/" in ini and "old.lan" not in ini
    # what was there before is kept aside, not deleted
    aside = [p for p in tmp_path.glob("forgejo.before-restore-*") if p.is_dir()]
    assert len(aside) == 1
    c = sqlite3.connect(aside[0] / "data" / "forgejo.db")
    assert c.execute("SELECT name FROM repository").fetchall() == [("victor/later",)]
    c.close()
    assert not list((tmp_path / "run").glob("restore.*"))


@needs_bash
def test_a_restore_that_does_not_come_up_puts_todays_data_back(tmp_path):
    s = Server(tmp_path)
    _full(s)
    assert s.run("backup").returncode == 0
    dump = next(s.nas.glob("*.zip"))
    s.db("UPDATE repository SET note='today';")
    s.app_ini("today-key", "https://new.lan:3000/")
    # without the typed flag nothing happens at all
    r = s.run("restore", "--from", _posix(dump))
    assert r.returncode == 2 and s.db() == [("victor/game", "today")]
    s.up(False)
    r = s.run("restore", "--from", _posix(dump), "--yes-replace-everything")
    assert r.returncode == 1 and "putting today's data back" in r.stderr, r.stdout + r.stderr
    assert s.db() == [("victor/game", "today")]
    assert "today-key" in s.conf.read_text(encoding="utf-8")
    assert not [p for p in tmp_path.glob("forgejo.before-restore-*") if p.is_dir()]


@needs_bash
def test_a_dump_that_is_no_dump_changes_nothing(tmp_path):
    s = Server(tmp_path)
    _full(s)
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("notes.txt", "x")
    r = s.run("restore", "--from", _posix(bad), "--yes-replace-everything")
    assert r.returncode == 1 and "holds no database dump" in r.stderr
    assert s.db() == [("victor/game", "it's here")]
    log = tmp_path / "calls.log"
    assert not log.exists() or "stop forgejo" not in log.read_text(encoding="utf-8")
