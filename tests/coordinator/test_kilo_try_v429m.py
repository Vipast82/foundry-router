"""kilo-delete-try: what Kilo's own delete frees, tried on a copy of a made-up database with a stand-in for Kilo.
The real database stays as it was, byte for byte, and the copy is gone at the end, whatever happens."""
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import foundry_platform as plat
from foundry_coordinator import cli, kilo_try as T
from foundry_coordinator.supervisor import pid_alive
from tests.stand_in import stand_in
from tests.training.helpers import KILO_SCHEMA

STUB = Path(__file__).with_name("stub_kilo_serve.py")
PRIVATE = {"SOME_API_KEY": "example-key-2", "GH_TOKEN": "example-key-3", "DATABASE_URL": "postgres://user" + ":example-key-4@db.example.com/x",
           "DB_PASS": "example-key-5", "MYSQL_PWD": "example-key-6", "REPO_URL": "https://example-key-7" + "@git.example.com/x",
           "HTTPS_PROXY": "http://proxy.example.com:8080", "NO_PROXY": "private-host", "KILO_CONFIG": "private-folder/kilo.jsonc"}
# as the lines stand in Kilo's own program (7.8.32), other names for what is short there
RULE = ('env={KILO_DB:process.env.KILO_DB,X:1};function w(){if(ab.KILO_DB){if(ab.KILO_DB===":memory:"||isA(ab.KILO_DB))return ab.KILO_DB;'
        'return j(d.data,ab.KILO_DB)}} n({command:"path",describe:"print the database path"}) n({command:"paths",describe:"show global paths (data)"})')


@pytest.fixture()
def kilo(tmp_path, monkeypatch):
    """(run(mode, *args) -> (code, text), the database, the folder of the copy)."""
    db = tmp_path / "real" / "kilo.db"
    db.parent.mkdir()
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(KILO_SCHEMA + "CREATE TABLE event (id TEXT PRIMARY KEY, aggregate_id TEXT, seq INTEGER, data TEXT);")
    for n in range(8):
        sid, parent = f"ses_{n}", "ses_0" if n == 1 else None
        c.execute("INSERT INTO session (id, project_id, parent_id, slug, directory, title, version, time_created, time_updated) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (sid, "p", parent, "s", "/work", f"title {n}", "7.8.8", n, n))
        c.execute("INSERT INTO message VALUES (?,?,?,?,?)", (f"m{n}", sid, n, n, "{}"))
        for k in range(5):
            c.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", (f"p{n}-{k}", f"m{n}", sid, n, n, "x" * 2000))
            c.execute("INSERT INTO event VALUES (?,?,?,?)", (f"e{n}-{k}", sid, k, "y" * 20000))
    c.execute("INSERT INTO credential VALUES ('c', 'x', 'provider', 'private-key-1', 1, 1)")
    c.execute("INSERT INTO session_share VALUES ('ses_0', 'sh', 'private-share-1', 'https://example.com/s', 1, 1)")
    c.commit()
    exe = tmp_path / ("kilo" + plat.script_ext())
    told = tmp_path / "told.json"                     # what the stand-in reads: this PC's variables do not reach it
    stand_in(exe, f'@"{sys.executable}" "{STUB}" "{told}" %*\r\n@exit /b\r\n{RULE}\r\n' if exe.suffix == ".cmd" else
             f'#!/bin/sh\nexec "{sys.executable}" "{STUB}" "{told}" "$@"\n{RULE}\n')
    starts = tmp_path / "starts.txt"
    saw = tmp_path / "saw.json"

    def mode_(mode):
        told.write_text(json.dumps({"STUB_MODE": mode, "STUB_STARTS": str(starts), "STUB_SAW": str(saw), "STUB_DB": str(db)}), encoding="utf-8")
    mode_("clean")
    for k, v in PRIVATE.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LC_MESSAGES", "C")

    def state():
        return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in db.parent.iterdir()
                if not p.name.endswith("-shm")}
    before = state()
    where = tmp_path / "copies"

    def run(mode="clean", *args, out=None):
        mode_(mode)
        lines = []
        code = T.run(str(db), str(exe), str(where), *(args or (2,)), state=str(tmp_path / "state"), out=out or lines.append)
        assert not (where / T.FOLDER).exists(), "the copy is still there"
        if saw.exists():
            d = json.loads(saw.read_text(encoding="utf-8"))
            assert not pid_alive(d["pid"]), "the stand-in still runs"
        if mode != "elsewhere":
            assert state() == before, "the real database was changed"
        assert "private-" not in "\n".join(lines) and "example-key-" not in "\n".join(lines)
        return code, "\n".join(lines)
    run.db, run.where, run.saw, run.exe, run.starts, run.state = db, where, saw, exe, starts, tmp_path / "state"
    yield run
    c.close()


def test_a_delete_that_empties_every_table(kilo):
    code, text = kilo()
    assert code == 0, text
    assert "Kilo 7.8.8-stand-in: 2 deletes" in text and "1 went with their parent session" in text
    assert "every table lost the rows of these sessions" in text and "did not shrink" in text and "free inside it" in text
    [event] = [x.split() for x in text.splitlines() if x.startswith("event ")]
    assert event[1:5] == ["40", "25", "15", "0"]                       # rows, after, of these three sessions, after
    assert "It needs" in text and text.index("It needs") < text.index("Copying")
    d = json.loads(kilo.saw.read_text(encoding="utf-8"))
    # it got no key and no folder of the real one, and the copy it opened had no sign-in and no share
    assert d["private"] == [0, 0]
    names = {n.upper() for n in d["names"]}
    nets = {"HTTPS_PROXY", "NO_PROXY"}                                 # (the suite's own guard gives these to every child)
    assert names & set(PRIVATE) <= nets and {"PATH", "LC_MESSAGES", "KILO_DB"} <= names
    (kilo.where / "asked").mkdir(parents=True)
    given = {n.upper() for n in T.Kilo(str(kilo.exe), kilo.where / "asked").env()}
    assert given & set(PRIVATE) == set() and {"PATH", "LC_MESSAGES", "KILO_DB"} <= given
    home = str(kilo.where / T.FOLDER)
    for k in ("HOME", "USERPROFILE", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        assert d["folders"][k].startswith(home), k
    assert os.path.normcase(os.path.realpath(d["cwd"])).startswith(os.path.normcase(os.path.realpath(kilo.where)))


def test_a_delete_that_leaves_the_large_table_as_it_is(kilo):
    code, text = kilo("keeps")
    assert code == 0 and "event kept rows of these sessions" in text and "every table lost" not in text


def test_a_delete_after_which_the_file_is_smaller(kilo):
    code, text = kilo("vacuum", 7)
    assert code == 0 and "the file shrank from" in text


def test_a_kilo_that_works_on_another_database_is_found_before_anything_is_deleted(kilo):
    code, text = kilo("elsewhere")
    assert code == 1 and "Nothing was deleted" in text
    c = sqlite3.connect(kilo.db)
    assert c.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 8
    c.close()


@pytest.mark.parametrize("mode, says", [("other", "would open another database"), ("silent", "does not answer `kilo db path`"),
                                        ("folder", "config folder is not the one made for it")])
def test_a_kilo_that_does_not_say_the_copys_folder_gets_no_copy(kilo, mode, says):
    code, text = kilo(mode)
    assert code == 1 and says in text and "nothing was copied" in text and "Copying" not in text
    assert "serve" not in kilo.starts.read_text(encoding="utf-8")


def test_a_program_without_the_lines_is_never_started(kilo):
    """Both ways the lines can stand in a program; one line missing is enough to stop."""
    text = kilo.exe.read_text(encoding="utf-8")
    big = kilo.exe.with_name("wide.bin")
    big.write_bytes(b"\x00\x01" + RULE.encode("utf-16-le") + b"\x07")
    assert T.reads_kilo_db(kilo.exe) == "" and T.reads_kilo_db(big) == ""
    big.write_bytes(RULE.replace("return ab.KILO_DB;", "return zz.KILO_DB;").encode("utf-16-le"))
    assert "full path in KILO_DB" in T.reads_kilo_db(big)
    for gone in ("KILO_DB:process.env.KILO_DB", 'ab.KILO_DB===":memory:"', "print the database path", "show global paths"):
        kilo.exe.write_text(text.replace(gone, "x"), encoding="utf-8", newline="")
        code, said = kilo()
        assert code == 1 and "may open its real database" in said and "does not show" in said, gone
    assert not kilo.starts.exists() and not kilo.state.exists()


def test_the_program_behind_npms_script_is_found(tmp_path):
    name = "kilo.exe" if plat.is_windows() else "kilo"
    script = tmp_path / "npm" / "kilo"
    real = tmp_path / "npm" / "node_modules" / "@kilocode" / "cli" / "node_modules" / "@kilocode" / "cli-x-x64" / "bin" / name
    real.parent.mkdir(parents=True)
    real.write_text("program")
    script.write_text("script")
    assert T.program_of(str(script)) == real.resolve()


def test_what_a_hard_kill_left_goes_at_the_coordinators_next_start(kilo):
    """The command was killed while its Kilo ran: Kilo, the copy and the note are gone after the next start."""
    home = kilo.where / T.FOLDER
    T._claim(home, str(kilo.state), print)
    k = T.Kilo(str(kilo.exe), home)
    k.db.parent.mkdir(parents=True)
    T.copy_db(kilo.db, k.db)
    c = sqlite3.connect(k.db)
    c.executescript("DELETE FROM credential; DELETE FROM session_share;")
    c.close()
    k.start()
    pid = json.loads(kilo.saw.read_text(encoding="utf-8"))["pid"]
    try:
        assert str(home) in T.clean_left(str(kilo.state))
        assert not home.exists() and not (kilo.state / T.LEFT).exists()
        assert k.proc.wait(timeout=20) != 0 and not pid_alive(pid)          # it was ended, it did not end by itself
    finally:
        k.stop()
    assert T.clean_left(str(kilo.state)) == ""


def test_an_older_copy_in_another_folder_goes_at_the_next_run(kilo, tmp_path):
    """Killed with --folder elsewhere, then run again in the usual place: the note names one folder only."""
    other = tmp_path / "elsewhere" / T.FOLDER
    T._claim(other, str(kilo.state), print)
    n = other / T.NOTE
    n.write_text(n.read_text(encoding="utf-8").replace(f"Process {os.getpid()}", "Process 999999999"), encoding="utf-8")
    code, text = kilo()
    assert code == 0 and f"an earlier run left was removed: {other}" in text and not other.exists()
    # one that runs still is not forgotten for a second one
    T._claim(other, str(kilo.state), print)
    n.write_text(n.read_text(encoding="utf-8").replace(f"Process {os.getpid()}", f"Process {os.getppid()}"), encoding="utf-8")
    code, text = kilo()
    assert code == 1 and "runs already" in text and (kilo.state / T.LEFT).read_text(encoding="utf-8") == str(other)


class _Yes(BaseHTTPRequestHandler):
    """Somebody else's program: it says yes to whatever is asked."""
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def _leftover(run, **last):
    home = run.where / T.FOLDER
    T._claim(home, str(run.state), print)
    with open(home / T.NOTE, "a", encoding="utf-8") as f:
        f.write(json.dumps({"password": "made-up", **last}) + "\n")
    return home


def test_a_strangers_process_is_never_ended(kilo, monkeypatch):
    ended = []
    monkeypatch.setattr(T.plat, "term_tree", ended.append)
    yes = ThreadingHTTPServer(("127.0.0.1", 0), _Yes)
    threading.Thread(target=yes.serve_forever, daemon=True).start()
    try:
        home = _leftover(kilo, kilo=os.getppid(), began=T.procjob._create_time(os.getppid()) - 100, port=yes.server_port)
        assert str(home) in T.clean_left(str(kilo.state)) and not home.exists() and ended == []
    finally:
        yes.shutdown()
        yes.server_close()


def test_a_number_that_was_given_again_is_not_ended(kilo, monkeypatch):
    """It is our Kilo that answers, but the process of that number began at another time: said, and nothing ended."""
    ended = []
    with monkeypatch.context() as m:
        m.setattr(T.plat, "term_tree", ended.append)
        m.setattr(T.Kilo, "call", lambda self, *a: (200 if self.password == "made-up" else 401, {}))
        home = _leftover(kilo, kilo=os.getppid(), began=12345.0, port=1)
        said = T.clean_left(str(kilo.state))
        assert "end it by hand" in said and f"process {os.getppid()}" in said and str(home) in said and home.is_dir() and (kilo.state / T.LEFT).exists() and ended == []


@pytest.mark.parametrize("args, ends", [(["serve", "--port", "1"], True), (["something", "--port", "1"], False), (["serve", "--port", "12"], False)])
def test_a_kilo_that_was_stopped_while_it_started_up_is_ended_or_named(kilo, args, ends):
    """It does not answer yet. Its number, its start and how it was started say together that it is the one."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", *args], **plat.no_window_kw())
    try:
        home = _leftover(kilo, kilo=p.pid, began=T.procjob._create_time(p.pid), port=1)
        said = T.clean_left(str(kilo.state))
        if ends:
            assert p.wait(20) is not None and "was removed" in said and not home.exists()
        else:
            assert p.poll() is None and f"process {p.pid}" in said and "end it by hand" in said and home.is_dir()
    finally:
        p.kill()
        p.wait()


def test_a_kilo_that_refuses_or_does_not_start(kilo):
    code, text = kilo("refuses")
    assert code == 0 and "It refused 3 (HTTP 500)" in text and "did not delete all of them" in text
    code, text = kilo("dead")
    assert code == 1 and "did not start on the copy" in text and "password ..." in text


def test_too_little_room_is_said_before_anything_is_copied(kilo, monkeypatch):
    real = shutil.disk_usage
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda p: real(p)._replace(free=T.SPARE))
        m.setattr(T, "_claim", lambda d: pytest.fail("it went on"))
        code, text = kilo()
    assert code == 1 and "too little room" in text and "It needs" in text


@pytest.mark.parametrize("at", ["Copying", "Asking", "Starting", "Deleting"])
def test_ctrl_c_removes_the_copy(kilo, at):
    lines = []

    def out(x):
        lines.append(x)
        if x.startswith(at):
            if threading.current_thread() is threading.main_thread():
                signal.raise_signal(signal.SIGINT)
            raise KeyboardInterrupt
    before = signal.getsignal(signal.SIGINT)
    code, _ = kilo("clean", out=out)
    assert code == 130 and "Stopped." in lines and lines[-1].startswith("The copy is removed")
    assert signal.getsignal(signal.SIGINT) == before


def test_what_a_killed_run_left_goes_and_nothing_else_does(kilo):
    d = kilo.where / T.FOLDER
    d.mkdir(parents=True)
    (d / "mine.txt").write_text("somebody's")
    lines = []
    assert T.run(str(kilo.db), str(kilo.exe), str(kilo.where), 1, state=str(kilo.state), out=lines.append) == 1
    assert (d / "mine.txt").is_file() and "not one of this command's" in lines[-1]
    (d / T.NOTE).write_text(f"A copy. Process {os.getppid()}\n")
    assert T.run(str(kilo.db), str(kilo.exe), str(kilo.where), 1, state=str(kilo.state), out=lines.append) == 1
    assert d.is_dir() and "runs already" in lines[-1]
    (d / T.NOTE).write_text("A copy. Process 999999999\n")
    code, text = kilo()
    assert code == 0 and f"an earlier run left was removed: {d}" in text and not (kilo.state / T.LEFT).exists()


def test_a_copy_while_kilo_writes_on(kilo, tmp_path):
    """The log grows while the files are copied: the copy is one moment's state."""
    w = sqlite3.connect(kilo.db)
    w.execute("PRAGMA wal_autocheckpoint=0")
    real = T._copy

    def copy(a, b):
        real(a, b)
        w.execute("INSERT INTO message VALUES (?, 'ses_7', 1, 1, '{}')", (os.path.basename(b),))
        w.commit()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(T, "_copy", copy)
        T.copy_db(kilo.db, tmp_path / "c.db")
    c = sqlite3.connect(tmp_path / "c.db")
    assert c.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 9       # the one before the log was copied
    c.close()
    w.close()


def test_the_command_itself(kilo, capsys, tmp_path):
    args = ["--state", str(tmp_path / "state"), "kilo-delete-try", "--db", str(kilo.db), "--kilo", str(kilo.exe),
            "--folder", str(kilo.where), "--sessions", "1"]
    assert cli.main(args) == 0
    assert "FOUND: every table lost" in capsys.readouterr().out
    assert cli.main([*args[:4], str(tmp_path / "none.db")]) == 1
    assert "no Kilo database" in capsys.readouterr().out
