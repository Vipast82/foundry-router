"""v0.181.372 (13/R1): router.sh takes a release only when its SHA256SUMS is signed by the release
key, and only the commit that signed file names (@commit).

The release step of the shipped router.sh is cut from its text (between "# ---- release fetch" and
"# ---- end release fetch") and run under Git bash with the script's own helpers and its shared
signature block, a throwaway key pinned in that copy, a stand-in curl serving SHA256SUMS and
SHA256SUMS.sig, and a real git repository on disk as the release repository. The rest of router.sh
(Docker, the settings, the build) needs root and Docker and is not run here."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.release_key import unpinned
from tests.stand_in import stand_in as _write
from tests.test_installer_sig_sh_r2a_v358 import (BASH, BLOCK_END, BLOCK_START, CURL, _pinned, _posix,
                                                  keys, needs_bash)

ROOT = Path(__file__).resolve().parents[1]
REL, NEXT, OLDER = "0.181.9400", "0.181.9401", "0.181.9399"
assert keys                                                       # the fixture


def _router_text() -> str:
    return unpinned((ROOT / "install" / "router.sh").read_bytes().decode("utf-8"))


def _cut(text: str, start: str, end: str) -> str:
    assert text.count(start) == 1 and text.count(end) == 1
    return text[text.index(start):text.index(end) + len(end)]


def test_router_sh_carries_the_same_signature_block_as_the_other_installers():
    rt = _cut(_router_text(), BLOCK_START, BLOCK_END)
    ws = _cut(unpinned((ROOT / "install" / "workstation.sh").read_bytes().decode("utf-8")),
              BLOCK_START, BLOCK_END)
    assert rt == ws
    t = _router_text()
    assert t.index("sums_sig_check() {") < t.index('( sums_sig_check "') < t.index("git -C \"$APP\" fetch -q -f --no-tags")
    assert t.index("# ---- end release fetch") < t.index("INSTALLED=$(sed -n")


GIT_ENV = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
           "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")


def _git(cwd: Path, *a) -> str:
    return subprocess.run(["git", *GIT_ENV, *a], cwd=str(cwd), check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()


class World:
    """A source repository, its bare copy (the release repository) and a run folder."""

    def __init__(self, tmp: Path, kp):
        self.tmp, self.keys, self.n = tmp, kp, 0
        self.src, self.bare = tmp / "src", tmp / "remote.git"
        self.src.mkdir()
        _git(self.src, "init", "-q")
        self.commits = {}
        for rv, body in ((OLDER, "older\n"), (REL, "one\n"), (NEXT, "two\n")):
            (self.src / "foundry_router.txt").write_text(body, encoding="utf-8")
            _git(self.src, "add", "-A")
            _git(self.src, "commit", "-q", "-m", rv)
            _git(self.src, "tag", "-a", f"v{rv}", "-m", rv)
            self.commits[rv] = _git(self.src, "rev-parse", "HEAD")
        _git(tmp, "clone", "-q", "--bare", str(self.src), str(self.bare))
        self.repo = "file:///" + _posix(self.bare).lstrip("/")
        self.dir = tmp / "opt"

    def sums(self, rv: str, commit: str | None = None) -> bytes:
        lines = [f"{'0' * 64}  install/router.sh", f"@release  {rv}", "@file  SHA256SUMS"]
        if commit != "":
            lines.append(f"@commit  {commit or self.commits[rv]}")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def run(self, rv: str, *, sums: bytes | None, sig: bytes | None, signers: str | None = None,
            **env):
        self.n += 1
        d, b = self.tmp / f"stub{self.n}", self.tmp / f"bin{self.n}"
        d.mkdir()
        b.mkdir()
        for t in ("awk", "rm", "mv", "mktemp", "cat", "cp", "install", "sed", "grep", "mkdir", "ls"):
            _write(b / t, f'#!/usr/bin/bash\nexec /usr/bin/{t} "$@"\n')
        _write(b / "ssh-keygen", '#!/usr/bin/bash\nexec /usr/bin/ssh-keygen "$@"\n')
        _write(b / "git", f'#!/usr/bin/bash\nexec "{_posix(shutil.which("git"))}" "$@"\n')
        _write(b / "curl", CURL)
        if sums is not None:
            (d / "sums").write_bytes(sums)
        if sig is not None:
            (d / "sig").write_bytes(sig)
        text = _router_text()
        helpers = "\n".join(re.findall(r"^(?:bold|ok|warn|die)\(\)\s.*$", text, re.M))
        block = _cut(text, BLOCK_START, BLOCK_END)
        block = _pinned(block if block.startswith("\n") else "\n" + block,
                        signers if signers is not None else self.keys.release, REL)
        step = _cut(text, "# ---- release fetch", "# ---- end release fetch")
        script = (f"set -euo pipefail\nREPO='{self.repo}'\nDIR='{_posix(self.dir)}'\nAPP=\"$DIR/app\"\n"
                  f"VERSION='{rv}'\n{helpers}\n{block}\n{step}\necho STEP-DONE\n")
        f = self.tmp / f"step{self.n}.sh"
        f.write_bytes(script.encode("utf-8"))
        base = {"PATH": str(b), "STUB_LOG": _posix(d / "log"), "STUB_DIR": _posix(d),
                "HOME": str(self.tmp), "TEMP": str(self.tmp), "TMP": str(self.tmp),
                "TMPDIR": _posix(self.tmp), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}
        r = subprocess.run([BASH, _posix(f)], capture_output=True, timeout=180, env={**base, **env})
        out, err = r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
        log = (d / "log").read_text(encoding="utf-8") if (d / "log").exists() else ""
        return r.returncode, out, err, log

    @property
    def app(self) -> Path:
        return self.dir / "app"

    def head(self) -> str:
        return _git(self.app, "rev-parse", "HEAD")


@pytest.fixture()
def world(tmp_path, keys):
    return World(tmp_path, keys)


def _nothing_installed(w: World):
    assert not w.app.exists() and not (w.dir / "app.new").exists()


@needs_bash
def test_a_signed_release_is_installed_at_the_commit_its_sums_name(world):
    w = world
    sums = w.sums(REL)
    rc, out, err, _ = w.run(REL, sums=sums, sig=w.keys.sign(sums))
    assert rc == 0 and "STEP-DONE" in out, out + err
    assert f"v{REL}'s SHA256SUMS is signed by the release key" in out
    assert w.head() == w.commits[REL]
    assert (w.app / "foundry_router.txt").read_text(encoding="utf-8") == "one\n"
    # an upgrade to the next signed release
    sums = w.sums(NEXT)
    rc, out, err, _ = w.run(NEXT, sums=sums, sig=w.keys.sign(sums))
    assert rc == 0 and f"-> v{NEXT}" in out, out + err
    assert w.head() == w.commits[NEXT]


@needs_bash
def test_a_tag_on_another_commit_than_the_signed_one_changes_nothing(world):
    w = world
    sums = w.sums(REL, commit=w.commits[OLDER])           # signed, but names another commit
    rc, out, err, _ = w.run(REL, sums=sums, sig=w.keys.sign(sums))
    assert rc != 0 and "STEP-DONE" not in out
    assert f"is commit {w.commits[REL]}, not {w.commits[OLDER]} that its signed SHA256SUMS names: " \
           "stopped, nothing changed" in err, out + err
    _nothing_installed(w)
    # an upgrade: the checkout, its HEAD and its tags stay as they were
    good = w.sums(REL)
    assert w.run(REL, sums=good, sig=w.keys.sign(good))[0] == 0
    tags = _git(w.app, "show-ref", "--tags")
    bad = w.sums(NEXT, commit=w.commits[OLDER])
    rc, out, err, _ = w.run(NEXT, sums=bad, sig=w.keys.sign(bad))
    assert rc != 0 and "not " + w.commits[OLDER] in err, out + err
    assert w.head() == w.commits[REL] and _git(w.app, "show-ref", "--tags") == tags
    assert (w.app / "foundry_router.txt").read_text(encoding="utf-8") == "one\n"


@needs_bash
def test_an_unsigned_or_wrongly_signed_release_or_one_with_no_commit_stops(world):
    w = world
    sums = w.sums(REL)
    rc, out, err, _ = w.run(REL, sums=sums, sig=None)                     # no signature
    assert rc != 0 and f"v{REL}'s SHA256SUMS is not signed, or its signature could not be read" in err
    rc, out, err, _ = w.run(REL, sums=sums, sig=w.keys.sign(sums, "other"))   # another key
    assert rc != 0 and "is not signed by the release key" in err
    rc, out, err, _ = w.run(REL, sums=None, sig=None)                     # no SHA256SUMS at all
    assert rc != 0 and f"v{REL}'s signed SHA256SUMS (the commit it names) could not be read" in err
    nocommit = w.sums(REL, commit="")
    rc, out, err, _ = w.run(REL, sums=nocommit, sig=w.keys.sign(nocommit))
    assert rc != 0 and "(the commit it names) could not be read" in err
    rc, out, err, _ = w.run(OLDER, sums=None, sig=None)                   # before the first signed one
    assert rc != 0 and f"v{OLDER} is older than v{REL}, the first signed release" in err
    _nothing_installed(w)


@needs_bash
def test_the_unverified_override_and_a_fork_go_on_with_a_warning(world):
    w = world
    rc, out, err, _ = w.run(OLDER, sums=None, sig=None, FOUNDRY_ALLOW_UNVERIFIED="1")
    assert rc == 0 and "STEP-DONE" in out, out + err
    assert "NOT VERIFIED" in out + err and w.head() == w.commits[OLDER]
    # FOUNDRY_REPO by hand: no SHA256SUMS is read at all
    rc, out, err, log = w.run(REL, sums=None, sig=None, FOUNDRY_REPO=w.repo)
    assert rc == 0 and "FOUNDRY_REPO is set" in out + err and log == "", out + err + log
    assert w.head() == w.commits[REL]
    # the override never passes a wrong signature
    sums = w.sums(NEXT)
    rc, out, err, _ = w.run(NEXT, sums=sums, sig=w.keys.sign(sums, "other"),
                            FOUNDRY_ALLOW_UNVERIFIED="1")
    assert rc != 0 and "is not signed by the release key" in err and w.head() == w.commits[REL]
