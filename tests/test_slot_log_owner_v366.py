"""v0.181.366: a slot whose build.log and locks root made (slot-1, 2026-12-21). The repair installed
foundry-slot, which runs as studio and could not write the log: no image was built, and the output
showed the build of 2026-11-01, "Container studio-slot Started" and all.

Here the whole setup-host.sh --repair runs with the release's real foundry-slot.sh. "root's" file is
a read-only one, and only the stand-in chown makes it writable. (Run with real users in Docker by
hand; the tests' own user cannot make another user's file.)"""
from __future__ import annotations

import os
import re

import pytest

import tests.test_release_fetch_sh_v363 as H
from tests.test_release_fetch_sh_v363 import FS, LOGGED, SH, posix, slot_env

pytestmark = H.pytestmark
OLD_LOG = "NOVEMBER BUILD\n Container studio-slot Recreated\n Container studio-slot Started\n"
DOCKER = r'''case "$*" in
    *State.Running*) echo false ;;
    *Mounts*Name*) echo "${VOLUME:-}" ;;
    "build "*) echo "THIS BUILD"; [ -z "${FAIL_BUILD:-}" ] ;;
    "compose up -d") echo "THIS COMPOSE UP"; [ -z "${FAIL_UP:-}" ] ;;
esac'''
# what chown does for studio: the file can be written (a link itself is never touched)
CHOWN = r'''for a in "$@"; do case "$a" in */build.log|*/.*) [ -L "$a" ] || /usr/bin/chmod u+w "$a" ;; esac; done'''


@pytest.fixture()
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "IMAGE", {**H.IMAGE, FS: H.text_of(FS)})
    h = H.Host(tmp_path)
    for name, body in (("docker", DOCKER), ("chown", CHOWN), ("flock", ""), ("seq", "")):
        h.put(h.bin / name, LOGGED + body + "\n")
    h.answer("slot", None)
    slot_env(h, url=h.http.url, fp="")
    yield h
    for p in h.root.iterdir():
        if p.is_file() and not p.is_symlink():
            p.chmod(0o644)
    h.stop()


def roots(h, *names) -> None:
    for n in names:
        (h.root / n).write_text(OLD_LOG if n == "build.log" else "", encoding="utf-8", newline="\n")
        (h.root / n).chmod(0o444)


def repair(h, **env):
    return h.sh(SH, "--repair", "--router", h.http.url, **env)


def update(h, **env):
    return h.sh(FS, "update", "--root", posix(h.root), "--version", H.REL, "--source", posix(h.work),
                "--min-free-gb", "0", STUB_AS="studio", **env)


def chowned(r) -> list:
    return [ln.rsplit("/", 1)[1].rstrip("]") for ln in r.log.splitlines()
            if ln.startswith("as=root chown [-h] [--] [studio:studio] ")]


def test_a_repair_with_a_root_owned_build_log_builds_and_starts_the_slot(host):
    roots(host, "build.log", ".update.lock", ".slot.lock", ".busy.out")
    r = repair(host).ok()
    assert chowned(r) == ["build.log", ".update.lock", ".slot.lock", ".busy.out"]
    assert "build.log belongs to studio now (it was " in r.out
    lines = r.log.splitlines()
    build = next(i for i, ln in enumerate(lines) if ln.startswith("as=studio docker [build]"))
    assert max(i for i, ln in enumerate(lines) if "chown [-h]" in ln) < build
    assert "as=studio docker [compose] [up] [-d]" in lines
    # the log is this run's: the build, then the start
    assert (host.root / "build.log").read_text() == "THIS BUILD\nTHIS COMPOSE UP\n"
    assert "Recreated" not in r.text and "Permission denied" not in r.text
    assert f"studio-slot runs foundry/studio-slot:v{H.REL}" in r.out


def test_a_failed_step_shows_its_own_lines_and_never_an_older_build(host):
    roots(host, "build.log")
    r = repair(host, FAIL_BUILD="1")
    assert r.rc == 1 and "THIS BUILD" in r.err and "the build failed" in r.err
    assert "not built or not started: foundry-slot says why above" in r.err
    assert "NOVEMBER" not in r.text and "Recreated" not in r.text and "[compose] [up]" not in r.log
    # the start fails after a good build: only the start's lines
    r = update(host, FAIL_UP="1")
    assert r.rc == 1 and "docker compose up failed" in r.err
    assert "THIS COMPOSE UP" in r.err and "THIS BUILD" not in r.err


def test_foundry_slot_alone_replaces_a_log_it_cannot_write(host):
    """The switch timer or the coordinator, on a slot no repair has touched: the folder is studio's."""
    roots(host, "build.log")
    if os.access(host.root / "build.log", os.W_OK):
        pytest.skip("this user writes every file (root)")
    r = update(host).ok()
    assert chowned(r) == [] and (host.root / "build.log").read_text() == "THIS BUILD\nTHIS COMPOSE UP\n"


def test_a_log_that_cannot_be_written_at_all_is_named_and_nothing_runs(host):
    (host.root / "build.log").mkdir()
    r = update(host)
    assert r.rc == 1 and "build.log, so docker build did not run: Is a directory" in r.err, r.err
    assert "the build failed" not in r.err and "[build]" not in r.log and "[compose]" not in r.log


@pytest.mark.parametrize("args", [["switch-if-idle"], ["reseed", "--project", "game2"],
                                  ["reseed", "--project", "game2", "--signout"]])
def test_a_switch_or_reseed_with_no_log_changes_nothing(host, args):
    """The stop comes before the container goes down, before slot.env and before the marker."""
    (host.root / "build.log").mkdir()
    (host.root / "switch-pending").write_text("")
    dc = host.work / "contrib/studio-slot/proxmox"
    (host.root / "compose-dir").write_text(posix(dc) + "\n", newline="\n")
    was = (host.root / "slot.env").read_bytes()
    r = host.sh(FS, *args, "--root", posix(host.root), STUB_AS="studio", VOLUME="v_studio-home")
    step = "docker compose down" if "--signout" in args else "docker compose up"
    assert r.rc == 1 and f"so {step} did not run: Is a directory" in r.err, r.text + r.log
    assert "[compose]" not in r.log and "[volume] [rm]" not in r.log
    assert (host.root / "slot.env").read_bytes() == was
    assert (host.root / "switch-pending").exists() and not (host.root / "slot-switching").exists()


def test_root_changes_no_owner_through_a_link(host, tmp_path):
    """studio owns the folder: a link it puts at the log's name must not give it another file."""
    other = tmp_path / "roots-own"
    other.write_text("secret")
    try:
        (host.root / "build.log").symlink_to(other)
        os.link(other, host.root / ".slot.lock")
    except OSError:
        pytest.skip("no links here")
    r = repair(host)
    assert chowned(r) == [] and ".slot.lock is not studio's and stays so" in r.out


def test_upgrade_docker_leaves_no_root_owned_slot_lock(host):
    """It holds each slot's lock as root: studio makes the file when there is none."""
    repair(host).ok()
    (host.root / ".slot.lock").unlink(missing_ok=True)
    host.put(host.bin / "foundry-slot", LOGGED)
    host.put(host.bin / "touch", LOGGED + 'exec /usr/bin/touch "$@"\n')
    r = host.sh(SH, "--upgrade-docker").ok()
    assert re.search(r"^as=studio touch \[\S*/\.slot\.lock\]$", r.log, re.M), r.log
    assert '>>"$d/.slot.lock"' not in H.text_of(SH) and (host.root / ".slot.lock").exists()


def test_the_files_foundry_slot_writes_in_place_are_all_on_the_list():
    fs, sh = H.text_of(FS), H.text_of(SH)
    wrote = set(re.findall(r'(?:>>?|touch )\s*"\$ROOT/([\w.-]+)"', fs))
    assert {"build.log", ".update.lock", ".slot.lock", ".busy.out", "compose-dir"} <= wrote
    fn = sh[sh.index("own_slot_files() {"):sh.index("\n}\n", sh.index("own_slot_files() {"))]
    for name in wrote:
        assert f'"$d/{name}"' in fn, name
