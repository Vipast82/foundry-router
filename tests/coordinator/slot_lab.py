"""A make-believe slot on this machine for the slot clean-up's tests (v0.181.378): a bare copy, a
"container" that is a folder with checkouts, and a stand-in for ssh that runs what the coordinator
sends to the slot's host here, with the real scripts and the real git. Nothing is mocked in the
coordinator's own code; only `ssh`, `docker` and the container's processes are stand-ins."""
from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from foundry_coordinator import slot_trim as T
from tests.stand_in import stand_in

DAY = 86400
_MADE = Path(tempfile.mkdtemp(prefix="slot-lab-"))            # one history for all tests of a run
atexit.register(shutil.rmtree, _MADE, True)
NOW = 1_800_000_000

SSH = r'''import os, re, shlex, subprocess, sys
lab, bash = sys.argv[1], sys.argv[2]
rest = sys.argv[3:]
while rest and rest[0].startswith("-"):
    rest = rest[2:] if rest[0] in ("-o", "-p", "-i") else rest[1:]
with open(lab + "/ssh.log", "a", encoding="utf-8") as f:
    f.write(rest[1][:300].replace("\n", " ") + "\n")
if rest[0] != "studio@lab.invalid":                    # the slot's key opens the slot, nothing else
    with open(lab + "/stranger.log", "a", encoding="utf-8") as f:
        f.write(rest[0] + "\n")
    sys.exit(255)
if os.environ.get("LAB_LIMITED") and not rest[1].startswith(("docker exec ", "git-receive-pack ", "foundry-slot")):
    with open(lab + "/refused.log", "a", encoding="utf-8") as f:       # as slot-access.py
        f.write(rest[1][:200] + "\n")
    sys.exit(1)
drive = re.compile(r"(?<![\w/:])/(?=[A-Za-z]:/)")      # a Windows path as an ssh URL has it: /C:/...
a = [drive.sub("", x) for x in shlex.split(rest[1])]
env = dict(os.environ, HOST_LAB=lab)
env["PATH"] = lab + "/bin" + os.pathsep + env["PATH"]
if a[0] == "docker":
    a = a[1:]
    assert a.pop(0) == "exec"
    if a[0] == "-i":
        a.pop(0)
    assert a.pop(0) == "game-slot-1"
    env.update(HOME=lab + "/home", USERPROFILE=lab + "/home", SLOT_PROJECT=os.environ.get("LAB_SERVES", "game"))
    a = [x.replace("/work/game", lab + "/root/game.git") if "/home/work" not in x else
         re.sub(r"(?<![\w/])/work/game", lab + "/root/game.git", x) for x in a]
fail = os.environ.get("LAB_FAIL", "")
data = None
if "-I" in a and a[-1] == "-":
    a[0] = sys.executable
    data = re.sub(rb'(?<=")/(?=[A-Za-z]:/)', b"", sys.stdin.buffer.read())
    m = re.search(rb'\\"op\\": \\"(\w+)\\"', data.rsplit(b"sys.exit(main(", 1)[1])
    s = re.search(rb'\\"side\\": \\"(\w+)\\"', data.rsplit(b"sys.exit(main(", 1)[1])
    op = s.group(1).decode() + "." + m.group(1).decode()
    with open(lab + "/ops.log", "a") as f:
        f.write(op + "\n")
    if fail == op:                                   # the connection breaks before the step
        sys.exit(255)
    if fail == op + ":half":                         # ... or in the middle of its answer
        r = subprocess.run(a, env=env, input=data, stdout=subprocess.PIPE)
        sys.stdout.buffer.write(r.stdout[:len(r.stdout) // 2])
        sys.exit(255)
elif a[0] in ("sh", "bash"):
    a[0] = bash
elif a[0] == "git-receive-pack":
    a = ["git", "receive-pack", a[1]]
r = subprocess.run(a, env=env, input=data, cwd=lab)
sys.exit(r.returncode if r.returncode >= 0 else 255)
'''

DOCKER = '''#!/bin/sh
case "$1" in inspect) echo true ;; exec) exit "${LAB_BUSY:-1}" ;; esac
'''


def bash() -> str:
    if os.name == "nt":
        g = shutil.which("git")
        for p in (Path(g).parents[1] / "bin" / "bash.exe", Path(g).parents[2] / "bin" / "bash.exe"):
            if p.exists():
                return str(p)
    return shutil.which("bash") or ""


def git(cwd, *args, when: float = 0, rc: int = 0) -> str:
    env = {**os.environ, "GIT_CONFIG_COUNT": "5", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "t",
           "GIT_CONFIG_KEY_1": "user.email", "GIT_CONFIG_VALUE_1": "t@t", "GIT_CONFIG_KEY_2": "core.autocrlf",
           "GIT_CONFIG_VALUE_2": "false", "GIT_CONFIG_KEY_3": "advice.detachedHead", "GIT_CONFIG_VALUE_3": "false",
           "GIT_CONFIG_KEY_4": "gc.auto", "GIT_CONFIG_VALUE_4": "0"}
    if when:
        env.update(GIT_COMMITTER_DATE=f"{int(when)} +0000", GIT_AUTHOR_DATE=f"{int(when)} +0000")
    r = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == rc or rc is None, (args, r.stdout, r.stderr)
    return r.stdout.strip()


class Lab:
    """`ws`: the project's full checkout. `root`/game.git: the slot's bare copy. `home`: the container."""

    def __init__(self, tmp: Path, days: int = 60):
        self.dir = tmp / "lab"
        self.ws, self.root, self.home = tmp / "ws", self.dir / "root", self.dir / "home"
        for p in (self.ws, self.root, self.home / "work", self.dir / "bin"):
            p.mkdir(parents=True)
        self.bare = self.root / "game.git"
        (self.dir / "ssh.py").write_text(SSH, encoding="utf-8")
        d = self.dir / "bin" / "docker"
        stand_in(d, DOCKER)
        self.co = self.home / "work" / "game"
        self.slot = {"id": "slot-1", "container": "game-slot-1", "host": "studio@lab.invalid",
                     "ssh": [sys.executable.replace("\\", "/"), self._p(self.dir / "ssh.py"), self._p(self.dir), bash().replace("\\", "/")],
                     "game_push_url": f"ssh://studio@lab.invalid{'' if self._p(self.bare).startswith('/') else '/'}{self._p(self.bare)}",
                     "repo": self._p(self.co), "limited": False, "foundry_host_dir": self._p(self.root) + "/foundry"}
        if (made := _MADE / str(days)).exists():
            shutil.copytree(made / "ws", self.ws, dirs_exist_ok=True)
            shutil.copytree(made / "bare", self.bare)
            return
        git(self.ws, "init", "-q", "-b", "main")
        (self.ws / ".gitignore").write_text("tmp/\n")
        for i in range(days, -1, -1):                 # one commit a day; its big picture replaces the last one
            self.commit(f"day -{i}", {f"docs/evidence/S{i:02d}/a.png": os.urandom(50), "src/a.lua": f"return {i}\n",
                                      "docs/evidence/LAST/a.png": os.urandom(30000)}, when=NOW - i * DAY)
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        git(self.ws, "push", "-q", str(self.bare), "main:refs/heads/slot/_keep", "main:refs/heads/main")
        shutil.copytree(self.ws, made / "ws")
        shutil.copytree(self.bare, made / "bare")

    @staticmethod
    def _p(p) -> str:
        return str(p).replace("\\", "/")

    def commit(self, msg: str, files: dict, when: float = NOW, cwd=None) -> str:
        cwd = cwd or self.ws
        for rel, data in files.items():
            p = Path(cwd) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data if isinstance(data, bytes) else data.encode())
        git(cwd, "add", "-A", "-f", *files)
        git(cwd, "commit", "-q", "-m", msg, when=when)
        return git(cwd, "rev-parse", "HEAD")

    def at(self, day: int) -> str:
        """The main branch's commit of `day` days ago."""
        return git(self.ws, "rev-parse", f"main~{day}")

    def branch(self, name: str, base: str, when: float, files=None) -> str:
        """A sprint's branch with one commit, made on this machine."""
        git(self.ws, "checkout", "-q", "-b", name, base)
        c = self.commit(name, files or {f"src/{name.split('/')[-1]}.lua": f"-- {name}\n"}, when)
        git(self.ws, "checkout", "-q", "main")
        return c

    def checkout(self, name: str = "game", ref: str = "main") -> Path:
        co = self.home / "work" / name
        git(self.home, "clone", "-q", "--shared", self._p(self.bare), self._p(co))
        git(co, "config", "core.autocrlf", "false")
        git(co, "checkout", "-q", "--force", "--detach", f"origin/{ref}")
        return co

    def refs(self) -> dict:
        return dict(x.split(" ")[::-1] for x in git(self.bare, "for-each-ref", "--format=%(objectname) %(refname)").splitlines())

    def fsck(self, repo=None) -> None:
        git(repo or self.bare, "fsck", "--full", "--no-dangling")

    def size(self) -> int:
        return T.size_of(str(self.bare / "objects"))

    def ops(self) -> list:
        p = self.dir / "ops.log"
        return p.read_text().split() if p.exists() else []
