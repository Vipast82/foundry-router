"""v0.181.359 (phase 8 R3): install/git-server.sh sizes Forgejo's [attachment] MAX_SIZE to the
router's release (Victor 2026-12-18: "Installer raises it").

The router's copy job uploads each release's files (the Foundry Client's installers) to the git
server as release assets, which Forgejo's [attachment] MAX_SIZE (MB, default 2048) limits. The
installer's app.ini carries the key; `update` raises only that key in place, never lowers it, and
restarts Forgejo only when it changed.

The functions run here for real under Git bash (awk, mktemp, mv from Git's usr/bin), with curl,
python3, chown and chmod as stand-ins: curl serves a GitHub release answer from a file (nothing
reaches the network), python3 runs this test's own interpreter.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_create_lxc_sums_v356 import BASH, needs_bash

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "git-server.sh"
MB = 1024 * 1024

APP_INI = """APP_NAME = Foundry git
RUN_USER = git

[server]
PROTOCOL = https
HTTP_PORT = 3000

[repository]
DEFAULT_PRIVATE = private
ROOT = /var/lib/forgejo/data/forgejo-repositories

[mirror]
ENABLED = true

[log]
MODE = file
"""


def _posix(p) -> str:
    s = str(p).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", s)
    return f"/{m.group(1).lower()}/{m.group(2)}" if m else s


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _block() -> str:
    t = _text()
    a = t.index("# ---- Forgejo's attachment limit")
    b = t.index("write_app_ini() {", a)
    return t[a:b]


def _write(p: Path, text: str) -> None:
    p.write_bytes(text.encode("utf-8"))


class Run:
    def __init__(self, tmp: Path, release_json: str | None = None, curl_fails: bool = False):
        self.tmp = tmp
        self.stub = tmp / "stub"
        self.stub.mkdir(exist_ok=True)
        self.log = tmp / "calls.log"
        self.conf = tmp / "app.ini"
        api = tmp / "release.json"
        if release_json is not None:
            _write(api, release_json)
        _write(self.stub / "curl",
               "#!/usr/bin/bash\n"
               f'echo "curl $*" >> "{_posix(self.log)}"\n'
               + ("exit 22\n" if curl_fails or release_json is None else
                  f'cat "{_posix(api)}"\n'))
        _write(self.stub / "python3", f'#!/usr/bin/bash\nexec "{_posix(sys.executable)}" "$@"\n')
        for name in ("chown", "chmod"):
            _write(self.stub / name, f'#!/usr/bin/bash\necho "{name} $*" >> "{_posix(self.log)}"\n')

    def sh(self, body: str) -> subprocess.CompletedProcess:
        script = (
            "set -euo pipefail\n"
            f'CONF="{_posix(self.conf)}"\nGIT_USER=git\n'
            "say()  { printf '%s\\n' \"$*\"; }\n"
            "ok()   { printf 'OK %s\\n' \"$*\"; }\n"
            "warn() { printf 'WARN %s\\n' \"$*\" >&2; }\n"
            "die()  { printf 'DIE %s\\n' \"$*\" >&2; exit 1; }\n"
            + _block() + "\n" + body + "\n")
        p = self.tmp / "run.sh"
        _write(p, script)
        env = {"PATH": _posix(self.stub) + ":/usr/bin", "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
               "LC_ALL": "C"}
        return subprocess.run([BASH, _posix(p)], capture_output=True, text=True, timeout=60,
                              env=env, encoding="utf-8", errors="replace")

    def calls(self) -> str:
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""


def _rel(*sizes) -> str:
    import json
    return json.dumps({"tag_name": "v0.181.359",
                       "assets": [{"name": f"a{i}", "size": s} for i, s in enumerate(sizes)]})


@needs_bash
def test_the_need_is_twice_the_largest_file_in_256s_never_below_the_default(tmp_path):
    cases = [
        ((), "2048 0"),                                  # no files
        ((300 * MB, 5 * 1024), "2048 300"),              # well under: Forgejo's default
        ((1100 * MB,), "2304 1100"),                     # 2200 MB -> 2304
        ((1024 * MB,), "2048 1024"),                     # exactly 2048
        ((1024 * MB + 1,), "2304 1025"),
        ((3000 * MB, 10), "6144 3000"),
    ]
    for sizes, want in cases:
        r = Run(tmp_path, _rel(*sizes))
        out = r.sh('attach_need 0.181.359')
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == want, (sizes, out.stdout, out.stderr)
    # the GitHub API of that release, capped, nothing else
    assert ("curl -fsSL -m 20 --max-filesize 1048576 -H Accept: application/vnd.github+json "
            "https://api.github.com/repos/Vipast82/foundry-router/releases/tags/v0.181.359") in r.calls()


@needs_bash
def test_an_unreadable_release_or_a_bad_release_number_needs_the_default(tmp_path):
    for rj, fails in ((None, True), ("not json", False), ('{"assets": "x"}', False),
                      ('{"assets": [{"size": "big"}]}', False), ("[]", False)):
        r = Run(tmp_path, rj, curl_fails=fails)
        out = r.sh("attach_need 0.181.359")
        assert out.returncode == 0 and out.stdout.strip() == "2048 0", (rj, out.stdout, out.stderr)
    r = Run(tmp_path, _rel(5000 * MB))
    for bad in ("../x", "0.181", "v0.181.359", "0.181.359x", "1234567890.1.1", ""):
        (tmp_path / "calls.log").unlink(missing_ok=True)
        out = r.sh(f"attach_need '{bad}'")
        assert out.stdout.strip() == "2048 0" and "curl" not in r.calls(), bad


@needs_bash
def test_the_current_value_is_read_only_from_the_attachment_section(tmp_path):
    r = Run(tmp_path)
    for text, want in (
        (APP_INI, ""),
        (APP_INI + "\n[attachment]\nMAX_SIZE = 4096\n", "4096"),
        (APP_INI + "\n[attachment]\nENABLED = true\nMAX_SIZE=512  \n", "512"),
        ("[repository.upload]\nMAX_SIZE = 9\n[attachment]\nALLOWED_TYPES = x\n", ""),
        ("[attachment]\r\nMAX_SIZE = 300\r\n", "300"),
        ("[server]\nMAX_SIZE = 1\n", ""),
        # read as Forgejo's ini reader does: an inline comment and quotes (review, v0.181.359:
        # "4096 ; raised" read as not a number would have been lowered to the need)
        ("[attachment]\nMAX_SIZE = 4096 ; raised by hand\n", "4096"),
        ("[attachment]\nMAX_SIZE = 4096   # raised\n", "4096"),
        ('[attachment]\nMAX_SIZE = "4096"\n', "4096"),
        ("[attachment]\nMAX_SIZE = `512`\n", "512"),
        ("[attachment]\nMAX_SIZE = 4096;x\n", "4096"),       # check of the fixes: no space
        ("[attachment]\nMAX_SIZE = 4096#x\n", "4096"),
        ("[attachment]\nMAX_SIZE = '4096'\n", "4096"),
    ):
        _write(r.conf, text)
        out = r.sh("attach_current")
        assert out.returncode == 0 and out.stdout.strip() == want, (text, out.stdout)
    r.conf.unlink()
    assert r.sh("attach_current").stdout == ""


@needs_bash
def test_set_changes_only_that_key_and_keeps_every_other_byte(tmp_path):
    r = Run(tmp_path)
    cases = {
        # no section: added at the end
        "no section": (APP_INI, APP_INI + "\n[attachment]\nMAX_SIZE = 2304\n"),
        # the section without the key: the key at the end of the section
        "no key": (APP_INI + "\n[attachment]\nENABLED = true\n",
                   APP_INI + "\n[attachment]\nENABLED = true\nMAX_SIZE = 2304\n"),
        "no key, a section after": ("[attachment]\nENABLED = true\n[b]\nY = 2\n",
                                    "[attachment]\nENABLED = true\nMAX_SIZE = 2304\n[b]\nY = 2\n"),
        # a section in the middle with the key
        "the key": ("[a]\nX = 1\n[attachment]\nENABLED = true\nMAX_SIZE = 100\nPATH = p\n[b]\nY = 2\n",
                    "[a]\nX = 1\n[attachment]\nENABLED = true\nMAX_SIZE = 2304\nPATH = p\n[b]\nY = 2\n"),
        # the key written twice: one line left
        "twice": ("[attachment]\nMAX_SIZE = 1\nMAX_SIZE = 2\n[b]\n",
                  "[attachment]\nMAX_SIZE = 2304\n[b]\n"),
        # the section last, no key
        "last, no key": ("[a]\n[attachment]\n", "[a]\n[attachment]\nMAX_SIZE = 2304\n"),
        # another section's MAX_SIZE is never touched
        "other section": ("[repository.upload]\nMAX_SIZE = 9\n",
                          "[repository.upload]\nMAX_SIZE = 9\n\n[attachment]\nMAX_SIZE = 2304\n"),
    }
    for name, (before, after) in cases.items():
        _write(r.conf, before)
        out = r.sh("set_attach_max 2304")
        assert out.returncode == 0, (name, out.stderr)
        assert r.conf.read_bytes().decode("utf-8") == after, name
        assert not list(tmp_path.glob("app.ini.*")), "no temp file left"
    # owner and mode taken from the old file
    assert f"chown --reference={_posix(r.conf)}" in r.calls()
    assert f"chmod --reference={_posix(r.conf)}" in r.calls()


@needs_bash
def test_raise_never_lowers_and_says_what_it_did(tmp_path):
    big = _rel(1100 * MB)                       # needs 2304
    cases = [
        # (app.ini, release, changed?, the value after, text)
        (APP_INI, _rel(200 * MB), False, None, "attachment limit: 2048 MB is enough (the release's largest file is 200 MB)"),
        (APP_INI, big, True, "2304", "attachment limit: MAX_SIZE 2048 (default) → 2304 MB (the release's largest file is 1100 MB)"),
        (APP_INI + "[attachment]\nMAX_SIZE = 1000\n", big, True, "2304", "MAX_SIZE 1000 → 2304 MB"),
        (APP_INI + "[attachment]\nMAX_SIZE = 8192\n", big, False, "8192", "8192 MB is enough"),
        (APP_INI + "[attachment]\nMAX_SIZE = 2304\n", big, False, "2304", "2304 MB is enough"),
        (APP_INI + "[attachment]\nMAX_SIZE = lots\n", _rel(10), True, "2048", "MAX_SIZE lots → 2048 MB"),
        (APP_INI + "[attachment]\nMAX_SIZE = 8192 ; mine\n", big, False, "8192", "8192 MB is enough"),
    ]
    for ini, rel, changed, after, text in cases:
        r = Run(tmp_path, rel)
        _write(r.conf, ini)
        out = r.sh("if attach_plan 0.181.359; then attach_apply && echo CHANGED; else echo SAME; fi")
        assert out.returncode == 0, out.stderr
        assert ("CHANGED" if changed else "SAME") in out.stdout, (ini, out.stdout, out.stderr)
        assert text in out.stdout, (text, out.stdout)
        got = r.sh("attach_current").stdout.strip()
        assert got == (after or ""), (ini, got)
        if not changed:
            assert r.conf.read_bytes().decode("utf-8") == ini, "unchanged: the file is not rewritten"
    # a value that is not a number is named (printable, cut) when it is replaced
    r = Run(tmp_path, _rel(10))
    _write(r.conf, "[attachment]\nMAX_SIZE = \x1b[31mred" + "x" * 80 + "\n")
    out = r.sh("attach_plan 0.181.359 || true")
    assert "is not a number of MB: it is replaced" in out.stderr and "\x1b" not in out.stderr


def test_install_writes_the_key_sized_and_never_below_the_old_number():
    t = _text()
    w = t[t.index("write_app_ini() {"):t.index("do_install() {")]
    assert "[attachment]\nMAX_SIZE = $am\n" in w
    assert 'read -r am cam <<< "$(attach_need "$VERSION")"' in w
    assert 'if [[ "$cam" =~ ^[0-9]{1,9}$ ]] && [ "$cam" -gt "$am" ]; then am=$cam; fi' in w
    assert w.index("[repository]") < w.index("[attachment]") < w.index("[mirror]")
    # nothing else in the script edits MAX_SIZE; [repository.upload] is left alone
    assert t.count("set_attach_max ") == 2              # its comment and attach_apply's call
    assert "repository.upload" not in t.replace(
        "# [attachment] MAX_SIZE (MB, default 2048) limits. [repository.upload] is for", "")


def _update(r: Run, cur: str, latest: str, fetch_fail: bool = False,
            restart_fail: bool = False) -> subprocess.CompletedProcess:
    """The real do_update, its callees replaced (no router.env, so no self-update)."""
    t = _text()
    fn = t[t.index("do_update() {"):]
    fn = fn[:fn.index("\n}\n") + 3]
    log = _posix(r.log)
    stubs = f"""
VERSION=0.181.359
STATE="{_posix(r.tmp / 'state')}"
BIN="{_posix(r.tmp / 'forgejo')}"
API=/nonexistent
: > "$BIN"; : > "$BIN.new"
need_root() {{ :; }}
do_backup() {{ echo "backup" >> "{log}"; }}
fj_latest() {{ echo {latest}; }}
envget() {{ case "$2" in FJ_VERSION) echo {cur} ;; FJ_URL) echo https://git.test:3000 ;; esac; }}
envset() {{ echo "envset $2 $3" >> "{log}"; }}
fetch_forgejo() {{ echo "fetch $1" >> "{log}"; {"die 'the download failed'" if fetch_fail else ":"}; }}
systemctl() {{ echo "systemctl $*" >> "{log}"; {"[ \"$1\" != restart ]" if restart_fail else "return 0"}; }}
wait_up() {{ echo "wait_up" >> "{log}"; return 0; }}
write_api() {{ :; }}
do_report() {{ echo "report" >> "{log}"; }}
cp() {{ :; }}
"""
    return r.sh(stubs + fn + "do_update\necho UPDATE-DONE\n")


@needs_bash
def test_update_restarts_forgejo_only_when_the_value_changed(tmp_path):
    big, small = _rel(1100 * MB), _rel(200 * MB)
    # same Forgejo, the limit enough: app.ini untouched, no restart
    r = Run(tmp_path, small)
    _write(r.conf, APP_INI)
    out = _update(r, "11.0.1", "11.0.1")
    assert "UPDATE-DONE" in out.stdout, out.stderr
    assert r.conf.read_bytes().decode("utf-8") == APP_INI
    assert "systemctl" not in r.calls()
    # same Forgejo, the release needs more: only that key, one restart, after the backup
    (tmp_path / "b").mkdir()
    r = Run(tmp_path / "b", big)
    _write(r.conf, APP_INI)
    out = _update(r, "11.0.1", "11.0.1")
    assert "UPDATE-DONE" in out.stdout, out.stderr
    assert r.conf.read_bytes().decode("utf-8") == APP_INI + "\n[attachment]\nMAX_SIZE = 2304\n"
    calls = r.calls()
    assert calls.count("systemctl restart forgejo") == 1 and calls.index("backup") < calls.index("systemctl")
    assert "Forgejo restarted with the new attachment limit" in out.stdout
    # a Forgejo upgrade: written after the download, before the upgrade's own stop/start, no
    # restart of its own
    (tmp_path / "c").mkdir()
    r = Run(tmp_path / "c", big)
    _write(r.conf, APP_INI)
    out = _update(r, "11.0.1", "11.0.2")
    assert "UPDATE-DONE" in out.stdout, out.stderr
    calls = r.calls()
    assert "MAX_SIZE = 2304" in r.conf.read_text(encoding="utf-8")
    assert "systemctl restart" not in calls
    assert calls.index("fetch 11.0.2") < calls.index("systemctl stop forgejo") \
        < calls.index("systemctl start forgejo")
    # the download fails: app.ini is not changed (no value written that is not live)
    (tmp_path / "d").mkdir()
    r = Run(tmp_path / "d", big)
    _write(r.conf, APP_INI)
    out = _update(r, "11.0.1", "11.0.2", fetch_fail=True)
    assert out.returncode == 1 and "the download failed" in out.stderr
    assert r.conf.read_bytes().decode("utf-8") == APP_INI
    # a restart that fails warns and the update goes on (its report runs)
    (tmp_path / "e").mkdir()
    r = Run(tmp_path / "e", big)
    _write(r.conf, APP_INI)
    out = _update(r, "11.0.1", "11.0.1", restart_fail=True)
    assert "UPDATE-DONE" in out.stdout and "did not answer after the restart" in out.stderr, out.stderr


@needs_bash
def test_a_file_that_cannot_be_replaced_never_stops_the_update(tmp_path):
    r = Run(tmp_path, _rel(1100 * MB))
    _write(r.conf, APP_INI)
    _write(r.stub / "mv", "#!/usr/bin/bash\nexit 1\n")
    out = r.sh("if attach_plan 0.181.359; then attach_apply && echo CHANGED || echo KEPT; fi; echo GO-ON")
    assert "KEPT" in out.stdout and "GO-ON" in out.stdout, (out.stdout, out.stderr)
    assert "cannot replace" in out.stderr and "MAX_SIZE 2048 (default) → 2304" not in out.stdout
    assert r.conf.read_bytes().decode("utf-8") == APP_INI
    assert not list(tmp_path.glob("app.ini.*")), "the temp file is removed"
    # a temp file that cannot be made, or an awk that fails, is a warning too
    for tool in ("mktemp", "awk"):
        (r.stub / "mv").unlink()
        _write(r.stub / "mv", "#!/usr/bin/bash\nexec /usr/bin/mv \"$@\"\n")
        _write(r.stub / tool, "#!/usr/bin/bash\nexit 1\n")
        out = r.sh("ATTACH_TO=2304 ATTACH_FROM=2048 ATTACH_BIG=1100; "
                   "attach_apply && echo CHANGED || echo KEPT; echo GO-ON")
        assert "KEPT" in out.stdout and "GO-ON" in out.stdout, (tool, out.stdout, out.stderr)
        assert "attachment limit is not changed" in out.stderr, (tool, out.stderr)
        assert r.conf.read_bytes().decode("utf-8") == APP_INI
        assert not list(tmp_path.glob("app.ini.*")), tool
        (r.stub / tool).unlink()
