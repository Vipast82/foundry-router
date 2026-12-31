"""v0.181.426, install/router.sh --restore: the names are read and answered before a backup is put in place.
The script's own lines run with a stand-in for docker."""
import os
import subprocess
from pathlib import Path

import pytest

from tests.client.test_windows_foundry_slot_w3a_v346 import BASH, _posix, needs_bash

pytestmark = needs_bash
SH = (Path(__file__).parents[1] / "install" / "router.sh").read_text(encoding="utf-8")
NAMED = "restore staged: the backup of a day\nBefore it is put in place:\n  In this backup kim is an admin, and is none now"


def block():
    start = SH.index('if [ -n "$RESTORE" ]; then\n    # asked first')
    return SH[start:SH.index("# -- 5. start", start)]


def run(tmp_path, answer, said=NAMED, up="abc", fails=False):
    """answer=None: no terminal, the passphrase comes on stdin."""
    data = tmp_path / "data"
    (data / "restore" / "pending").mkdir(parents=True)
    (data / "restore" / "pending" / "READY").write_text("{}")
    (tmp_path / "one.fbak").write_text("x")
    (tmp_path / "said").write_text(said, encoding="utf-8", newline="\n")
    # the terminal: the passphrase, and the answer once the backup was read
    (tmp_path / "tty").write_text("pass phrase\n", newline="\n")
    (tmp_path / "answer").write_text(f"{answer or ''}\n", newline="\n")
    body = block()
    assert body.count('< "$TTY"') == 2
    script = f"""set -euo pipefail
cd '{_posix(tmp_path)}'
ok() {{ echo "OK $*"; }}; die() {{ echo "DIE $*"; exit 1; }}
install() {{ :; }}
docker() {{
    echo "$*" >> calls
    case "$*" in
        *" ps -q "*) printf '%s' '{up}' ;;
        *"foundry_router.backup restore"*) cat > passphrase; [ {int(fails)} = 0 ] || return 2; cp answer tty; cat said ;;
    esac
}}
RESTORE=one.fbak; DATA='{_posix(data)}'; HAVE_TTY={int(answer is not None)}
TTY=tty
""" + body + "echo WENT_ON\n"
    (tmp_path / "t.sh").write_text(script, encoding="utf-8", newline="\n")
    env = {**os.environ, "PATH": f"{Path(BASH).parent}{os.pathsep}{os.environ['PATH']}"}
    r = subprocess.run([BASH, _posix(tmp_path / "t.sh")], input=b"pass phrase\n" if answer is None else b"",
                       capture_output=True, timeout=60, env=env)
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    calls = (tmp_path / "calls").read_text()
    assert (tmp_path / "passphrase").read_text() == "pass phrase\n", out
    return r.returncode, out, calls, (data / "restore" / "pending").exists()


@pytest.mark.parametrize("answer", ["y", "yes", "Y"])
def test_yes_goes_on(tmp_path, answer):
    code, out, calls, staged = run(tmp_path, answer)
    assert code == 0, out
    assert "kim is an admin" in out and "WENT_ON" in out and staged and "compose start" not in calls


@pytest.mark.parametrize("answer", ["n", "", "what"])
def test_anything_else_cancels_and_starts_the_router_again(tmp_path, answer):
    code, out, calls, staged = run(tmp_path, answer)
    assert code == 1 and "DIE the restore was cancelled" in out and "WENT_ON" not in out
    assert not staged and "compose start" in calls and "started again as it was" in out


def test_no_of_a_router_that_did_not_run_starts_nothing(tmp_path):
    code, out, calls, staged = run(tmp_path, "n", up="")
    assert code == 1 and not staged and "compose start" not in calls and "started again" not in out


def test_without_a_terminal_the_names_are_printed_and_nothing_is_asked(tmp_path):
    code, out, _calls, staged = run(tmp_path, None)
    assert code == 0 and "kim is an admin" in out and "WENT_ON" in out and staged


def test_nothing_to_name_asks_nothing(tmp_path):
    code, out, _calls, staged = run(tmp_path, "", said="restore staged: the backup of a day")
    assert code == 0 and "WENT_ON" in out and staged


def test_a_refused_backup_is_as_before(tmp_path):
    code, out, calls, _staged = run(tmp_path, "y", fails=True)
    assert code == 1 and "DIE the restore was refused" in out and "compose start" in calls


def test_the_update_script_reads_who_is_no_admin_any_more(tmp_path):
    up = (Path(__file__).parents[1] / "install" / "router-update.sh").read_text(encoding="utf-8")
    fn, line = (next(x.strip() for x in up.splitlines() if x.strip().startswith(w)) for w in ("names() {", "users=$(names"))
    for out, want in (('{"ok": true, "off": ["own"], "users": ["kim", "robin"], "admins": [], "shut": ["lee"]}', "kim, robin||lee"),
                      ('{"ok": true, "users": [], "admins": ["kim"], "shut": []}', "|kim|"), ("", "||")):
        r = subprocess.run([BASH, "-c", f"out='{out}'\n{fn}\n{line}\nprintf '%s|%s|%s' \"$users\" \"$admins\" \"$shut\""], capture_output=True, timeout=30,
                           env={**os.environ, "PATH": f"{Path(BASH).parent}{os.pathsep}{os.environ['PATH']}"})
        assert r.stdout.decode() == want
